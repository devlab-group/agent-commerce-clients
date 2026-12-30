"""Discover gateway resources and pay with x402 within spending limits"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Mapping, MutableMapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal, Protocol
from urllib.parse import quote, urlsplit

import httpx
from x402 import x402Client
from x402.http.clients.httpx import PaymentError, x402_httpx_transport
from x402.http.utils import ResponseBodyTooLargeError, encode_payment_signature_header
from x402.mechanisms.evm.exact import ExactEvmScheme
from x402.schemas import AbortResult, NoMatchingRequirementsError

_LOG = logging.getLogger("agent_commerce_client")

# Supported EVM networks and their USDC contracts; None allows any asset on local Anvil
_USDC: dict[str, str | None] = {
    "eip155:31337": None,  # local Anvil
    "eip155:84532": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",  # Base Sepolia
    "eip155:421614": "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d",  # Arbitrum Sepolia
    "eip155:8453": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",  # Base
    "eip155:1": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48",  # Ethereum
    "eip155:137": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359",  # Polygon
    "eip155:42161": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831",  # Arbitrum One
    "eip155:43114": "0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E",  # Avalanche C-Chain
}
_TESTNETS = frozenset({"eip155:31337", "eip155:84532", "eip155:421614"})
_LIMIT = re.compile(r"[0-9]+(?:\.[0-9]{1,6})?")
_ATOMIC = re.compile(r"[0-9]+")
_GATEWAY_CODE = re.compile(r"[A-Z_]{1,64}")
_REASON = re.compile(r"[a-z0-9_]{1,64}")
_TX = re.compile(r"0x[0-9a-fA-F]{64}")
_UNITS = 1_000_000  # USDC has 6 decimals
_TIMEOUT = 60.0
_MAX_BODY = 10 << 20  # bytes in one response
# A lost reply can block the same call until the payment expires, and the gateway chooses that time
_MAX_VALIDITY = 3600
_APPROVALS = ("paid", "always", "never")
_NO_OFFER = "The gateway offered no exact USDC payment that expires within an hour on an allowed network"
_MAYBE_SENT = "; a payment may have been sent, repeat the call to check"
# Function selector for the USDC contract's authorizationState(address authorizer, bytes32 nonce)
_AUTHORIZATION_STATE = "0xe94a0102"
_RPC_URL = re.compile(r"https?://[^/\s]\S*")

# `paid` means the nonce is used. An unused nonce stays `pending` until a finalized
# block reaches expiry, then becomes `unpaid`. A failed or missing RPC check gives `unknown`.
AttemptStatus = Literal["paid", "unpaid", "pending", "unknown"]


class AgentCommerceError(Exception):
    """Client runtime failure with a short message for the model.

    Client messages start with the error code and omit secrets so frameworks can
    show the message alone. The codes are INPUT_INVALID, LIMIT_EXCEEDED,
    NETWORK_NOT_ALLOWED, PAYMENT_FAILED, PAYMENT_UNRESOLVED, BACKEND_ERROR
    (with `status`) and GATEWAY_UNREACHABLE. If the error identifies an open
    payment, pass `attempt_id` to `check_attempt` for its on-chain status.
    """

    def __init__(self, code: str, message: str, status: int | None = None, attempt_id: str | None = None) -> None:
        if not message.startswith(f"{code}: "):
            message = f"{code}: {message}"
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.attempt_id = attempt_id

    def __reduce__(self) -> tuple[Any, ...]:
        # `args` contains only the message, so supply the code and status for copying and unpickling
        return type(self), (self.code, self.message, self.status, self.attempt_id)


@dataclass(frozen=True)
class ResourceTool:
    """Gateway resource metadata for a framework tool"""

    name: str
    description: str
    input_schema: dict[str, Any]
    paid: bool
    needs_approval: bool


@dataclass(frozen=True)
class InvokeResult:
    """HTTP status, response body and decoded PAYMENT-RESPONSE, or None without a valid header"""

    status: int
    body: Any
    payment: dict[str, Any] | None
    redelivered: bool = False
    """True if the gateway returned the stored response of an earlier call"""


@dataclass(frozen=True)
class Attempt:
    """A signed payment saved for a possible repeat call"""

    id: str
    """EIP-3009 authorization nonce that identifies this attempt"""
    call: str
    """SHA-256 hash of the payer address, gateway URL, resource ID and input"""
    resource: str
    network: str
    asset: str
    """Address of the USDC token contract"""
    payer: str
    amount: int
    """Amount reserved in micro-USDC"""
    day: str
    """UTC day (`YYYY-MM-DD`) when the client reserved the amount"""
    expires_at: int
    """Unix timestamp in seconds when the payment authorization expires"""
    payment: str = field(repr=False)
    """Keep the `PAYMENT-SIGNATURE` value private because it can grant access to the paid response"""


class SpendStore(Protocol):
    """Daily spending counter in micro-USDC; `add` must be atomic"""

    def add(self, day: str, amount: int) -> int:
        """Add `amount` to the UTC day `day` (YYYY-MM-DD) and return the new total.

        A negative amount rolls back a reservation.
        """
        ...


class MemorySpendStore:
    """Spend store held in process memory"""

    def __init__(self) -> None:
        self._totals: dict[str, int] = {}
        self._lock = threading.Lock()

    def add(self, day: str, amount: int) -> int:
        with self._lock:
            total = self._totals[day] = self._totals.get(day, 0) + amount
            return total


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _limit(name: str, value: Any) -> int:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a decimal string such as '0.05'")
    if not _LIMIT.fullmatch(value):
        raise ValueError(f"{name} must be a non-negative decimal with at most 6 decimal places")
    return int(Decimal(value) * _UNITS)


def _usdc(units: int) -> str:
    return format(Decimal(units) / _UNITS, "f")


def _valid_url(url: str) -> bool:
    try:
        # Reading `port` checks the range before HTTPX parses the URL
        httpx.URL(url, port=urlsplit(url).port)
    except (ValueError, httpx.InvalidURL):
        return False
    return True


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _has(raw: dict[str, Any], key: str, item: str) -> bool:
    value = raw.get(key)
    return isinstance(value, list) and item in value


def _call_id(*parts: Any) -> str:
    """Ignore JSON object key order when matching a call to an open attempt"""
    # Convert keys to JSON strings before sorting so mixed key types can be compared
    sorted_json = json.dumps(json.loads(json.dumps(parts, allow_nan=False)), sort_keys=True)
    return hashlib.sha256(sorted_json.encode()).hexdigest()


def _header(response: httpx.Response, name: str) -> dict[str, Any] | None:
    # x402 headers carry base64-encoded JSON
    try:
        value = json.loads(base64.b64decode(response.headers[name], validate=True))
    except (KeyError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _gateway_code(response: httpx.Response) -> str | None:
    try:
        code = response.json().get("code")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, str) and _GATEWAY_CODE.fullmatch(code) else None


def _run(method: Any, *args: Any) -> Any:
    """Run an async method from sync code, including when an event loop is active"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(method(*args))
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, method(*args)).result()


class _Payment:
    """Track one invocation's x402 client, payment attempts and signing state"""

    def __init__(self, owner: AgentCommerceClient, resource: str = "", call: str = "") -> None:
        self._owner = owner
        self._resource = resource
        self._call = call
        self._attempts = 0
        self._reserved: tuple[str, int] | None = None
        # Set after the attempt store accepts the payment and before the client sends it
        self.attempt: Attempt | None = None
        self.error: AgentCommerceError | None = None
        client = x402Client()
        for network in owner._networks:
            client.register(network, owner._scheme)
        # Use the checks in `before` instead of x402's $1 cap and token allowlist
        # so higher max_per_call values and the local Anvil token remain usable
        client.set_spend_controls(False)
        # Filter before selection so an unacceptable offer cannot displace a USDC offer
        client.register_policy(lambda version, offers: [offer for offer in offers if owner._acceptable(offer)])
        client.on_before_payment_creation(self.before)
        client.on_after_payment_creation(self.after)
        client.on_payment_creation_failure(self.release)
        self.client = client

    def _abort(self, code: str, message: str) -> AbortResult:
        self.error = AgentCommerceError(code, message)
        return AbortResult(reason=code)

    def before(self, ctx: Any) -> AbortResult | None:
        owner = self._owner
        offer = ctx.selected_requirements
        # Reject a second payment attempt within this invocation
        self._attempts += 1
        if self._attempts > 1:
            return self._abort("PAYMENT_FAILED", "A second payment is not allowed for one invocation")
        if not owner._acceptable(offer):
            return self._abort("NETWORK_NOT_ALLOWED", _NO_OFFER)
        raw = offer.get_amount()
        if not _ATOMIC.fullmatch(raw):
            raise ValueError("invalid payment amount")
        amount = int(raw)
        price = _usdc(amount)
        if amount > owner._max_per_call:
            return self._abort(
                "LIMIT_EXCEEDED",
                f"Price {price} USDC exceeds the per-call limit of {_usdc(owner._max_per_call)} USDC",
            )
        day = _today()
        if owner._store.add(day, amount) > owner._max_per_day:
            owner._store.add(day, -amount)
            return self._abort("LIMIT_EXCEEDED", f"Price {price} USDC exceeds the remaining daily allowance")
        self._reserved = (day, amount)
        return None

    def release(self, ctx: Any) -> None:
        # Release the reservation for the original UTC day, even if signing failed after midnight
        if self._reserved:
            day, amount = self._reserved
            self._owner._store.add(day, -amount)

    def after(self, ctx: Any) -> None:
        payload = ctx.payment_payload
        # Give each payment a unique ID so ACG can find the stored response if we resend it
        extension = (payload.extensions or {}).get("payment-identifier")
        info = extension.get("info") if isinstance(extension, dict) else None
        if isinstance(info, dict) and isinstance(info.get("required"), bool):
            info["id"] = str(uuid.uuid4())
        authorization = payload.payload["authorization"]
        day, amount = self._reserved or ("", 0)
        attempt = Attempt(
            id=authorization["nonce"],
            call=self._call,
            resource=self._resource,
            network=payload.accepted.network,
            asset=payload.accepted.asset,
            payer=authorization["from"],
            amount=amount,
            day=day,
            expires_at=int(authorization["validBefore"]),
            payment=encode_payment_signature_header(payload),
        )
        self._save(attempt)
        # Keep the reservation because the saved payment can now settle
        self.attempt = attempt

    def _save(self, attempt: Attempt) -> None:
        # A failed write stops the request and triggers `release` during cleanup
        owner = self._owner
        owner._awaited.add(attempt.id)
        try:
            owner._attempts[attempt.id] = attempt
        except Exception:
            owner._awaited.discard(attempt.id)
            self._abort("PAYMENT_FAILED", "Payment attempt could not be saved; nothing was sent")
            # Clear any partial write before releasing the reservation, since a later call could resend the payment
            reserved, self._reserved = self._reserved, None
            owner._attempts.pop(attempt.id, None)
            self._reserved = reserved
            raise

    def failure(self, cause: BaseException) -> AgentCommerceError:
        if self.error is not None:
            return self.error
        if isinstance(cause, NoMatchingRequirementsError):
            return AgentCommerceError("NETWORK_NOT_ALLOWED", _NO_OFFER)
        if isinstance(cause, httpx.HTTPError):
            return _unreachable(self.attempt)
        if not self._attempts:
            # Treat a 402 that never reached the payment hook as an unreadable challenge
            return AgentCommerceError("BACKEND_ERROR", "Gateway returned HTTP 402", 402)
        message = "Payment could not be completed"
        if self.attempt is None:
            return AgentCommerceError("PAYMENT_FAILED", message)
        return AgentCommerceError("PAYMENT_FAILED", message + _MAYBE_SENT, attempt_id=self.attempt.id)


def _unreachable(attempt: Attempt | None) -> AgentCommerceError:
    message = "Gateway could not be reached"
    if attempt is None:
        return AgentCommerceError("GATEWAY_UNREACHABLE", message)
    return AgentCommerceError("GATEWAY_UNREACHABLE", message + _MAYBE_SENT, attempt_id=attempt.id)


class _Bounded(httpx.AsyncBaseTransport):
    """Limit the size of a response and the total time to read it, because HTTPX times each read separately"""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await asyncio.wait_for(self._exchange(request), _TIMEOUT)
        except asyncio.TimeoutError:
            raise httpx.ReadTimeout("request timed out", request=request) from None

    async def _exchange(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        body = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _MAX_BODY:
                    raise httpx.ReadError("response body is too large", request=request)
        finally:
            await response.aclose()
        # The body is already decoded, and these headers describe the encoded one
        encoded = ("content-encoding", "content-length", "transfer-encoding")
        headers = [(name, value) for name, value in response.headers.multi_items() if name not in encoded]
        return httpx.Response(response.status_code, headers=headers, content=bytes(body))

    async def aclose(self) -> None:
        await self._inner.aclose()


class AgentCommerceClient:
    """Discover and invoke ACG resources, paying with x402 within spending limits.

    Use `list_tools`, `invoke` and `check_attempt` for synchronous calls, or await
    `alist_tools`, `ainvoke` and `acheck_attempt`. The constructor raises ValueError
    or TypeError for invalid settings. At runtime, the client raises AgentCommerceError.

    Use `transport` to replace the HTTP transport in tests, for example with
    `httpx.MockTransport`. Each call closes the transport. Proxy environment
    variables are ignored.
    """

    def __init__(
        self,
        *,
        gateway_url: str,
        signer: Any,
        networks: Sequence[str],
        max_per_call: str,
        max_per_day: str,
        resources: Sequence[str] | None = None,
        allow_mainnet: bool = False,
        approval: str = "paid",
        spend_store: SpendStore | None = None,
        attempt_store: MutableMapping[str, Attempt] | None = None,
        rpc_urls: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(gateway_url, str):
            raise TypeError("gateway_url must be a string")
        parts = urlsplit(gateway_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("gateway_url must be an http or https URL")
        if "?" in gateway_url or "#" in gateway_url:
            raise ValueError("gateway_url must not have a query or a fragment")
        if not _valid_url(gateway_url):
            raise ValueError("gateway_url is not a valid URL")
        if signer is None or isinstance(signer, (str, bytes, bytearray)):
            raise TypeError("signer must be a wallet object such as an eth_account account, not a raw private key")
        if not (hasattr(signer, "address") and hasattr(signer, "sign_typed_data")):
            raise TypeError("signer must expose `address` and `sign_typed_data`")
        if isinstance(networks, str) or not isinstance(networks, Sequence):
            raise TypeError("networks must be a list of CAIP-2 network ids")
        if not networks:
            raise ValueError("networks must not be empty")
        if not isinstance(allow_mainnet, bool):
            raise TypeError("allow_mainnet must be a bool")
        for network in networks:
            if network not in _USDC:
                raise ValueError(f"networks may only hold: {', '.join(_USDC)}")
            if network not in _TESTNETS and not allow_mainnet:
                raise ValueError(f"{network} is a mainnet; pass allow_mainnet=True to allow it")
        if resources is not None and (isinstance(resources, str) or not isinstance(resources, Sequence)):
            raise TypeError("resources must be a list of resource ids")
        if approval not in _APPROVALS:
            raise ValueError("approval must be 'paid', 'always' or 'never'")
        if spend_store is not None and not callable(getattr(spend_store, "add", None)):
            raise TypeError("spend_store must provide add(day, amount)")
        if attempt_store is not None and not isinstance(attempt_store, MutableMapping):
            raise TypeError("attempt_store must be a mutable mapping such as a dict")
        if rpc_urls is not None and not isinstance(rpc_urls, Mapping):
            raise TypeError("rpc_urls must map a network to its JSON-RPC URL")
        for network, url in (rpc_urls or {}).items():
            if network not in networks:
                raise ValueError("rpc_urls may only list networks that are in networks")
            # Report the network because the RPC URL may contain an API key
            if not isinstance(url, str) or not _RPC_URL.fullmatch(url) or not _valid_url(url):
                raise ValueError(f"rpc_urls for {network} must be an http or https URL")
            if urlsplit(url).username or urlsplit(url).password:
                raise ValueError(f"rpc_urls for {network} must not contain a username or password")

        self._base = gateway_url.rstrip("/")
        self._networks = frozenset(networks)
        self._max_per_call = _limit("max_per_call", max_per_call)
        self._max_per_day = _limit("max_per_day", max_per_day)
        self._resources = None if resources is None else frozenset(resources)
        self._approval = approval
        self._store: SpendStore = spend_store if spend_store is not None else MemorySpendStore()
        self._attempts: MutableMapping[str, Attempt] = {} if attempt_store is None else attempt_store
        self._rpc_urls = dict(rpc_urls or {})
        # Skip attempts awaiting their first reply so parallel calls can pay separately
        self._awaited: set[str] = set()
        self._payer = str(signer.address)
        self._transport = transport
        self._scheme = ExactEvmScheme(signer)

    def _acceptable(self, offer: Any) -> bool:
        # Accept exact EIP-3009 offers on configured networks, using their USDC asset
        # Permit2 requires a prior on-chain approval; ACG returns 412 without it
        if offer.scheme != "exact" or offer.network not in self._networks:
            return False
        if (offer.extra or {}).get("assetTransferMethod") not in (None, "eip3009"):
            return False
        if offer.max_timeout_seconds > _MAX_VALIDITY:
            return False
        usdc = _USDC[offer.network]
        return usdc is None or offer.asset.lower() == usdc.lower()

    # Discovery

    def list_tools(self) -> list[ResourceTool]:
        """Return eligible gateway resources as tool descriptions"""
        return _run(self.alist_tools)

    async def alist_tools(self) -> list[ResourceTool]:
        """Async form of `list_tools`"""
        response = await self._send("GET", f"{self._base}/api/resources")
        if not 200 <= response.status_code < 300:
            raise _backend_error(response)
        try:
            items = response.json()["resources"]
        except (ValueError, KeyError, TypeError):
            items = None
        if not isinstance(items, list):
            raise AgentCommerceError(
                "BACKEND_ERROR", "Gateway returned an unexpected resource list", response.status_code
            )
        tools = []
        for raw in items:
            if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
                _LOG.warning("Skipping a resource without a string id")
                continue
            reason = self._skip_reason(raw)
            if reason:
                _LOG.warning("Skipping resource %s: %s", json.dumps(raw["id"]), reason)
                continue
            tools.append(self._describe(raw))
        return tools

    def _skip_reason(self, raw: dict[str, Any]) -> str | None:
        if not _has(raw, "exposedVia", "http"):
            return "not exposed over http"
        if _pricing(raw).get("type") != "free" and not _has(raw, "paymentMethods", "x402"):
            return "not payable with x402"
        if self._resources is not None and raw["id"] not in self._resources:
            return "not in the resources allowlist"
        return None

    def _describe(self, raw: dict[str, Any]) -> ResourceTool:
        pricing = _pricing(raw)
        paid = pricing.get("type") != "free"
        summary = _text(raw.get("description")) or _text(raw.get("name")) or raw["id"]
        if not summary.endswith((".", "!", "?")):
            summary += "."
        if not paid:
            price = "Free."
        elif (
            pricing.get("type") == "fixed"
            and isinstance(pricing.get("amount"), str)
            and isinstance(pricing.get("currency"), str)
        ):
            price = f"Costs {pricing['amount']} {pricing['currency']} per call."
        else:
            price = "Paid."
        schema = raw.get("inputSchema")
        return ResourceTool(
            name=raw["id"],
            description=f"{summary} {price}",
            input_schema=schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
            paid=paid,
            needs_approval=(paid if self._approval == "paid" else self._approval == "always"),
        )

    # Invocation

    def invoke(self, resource: str, input: dict[str, Any] | None = None) -> InvokeResult:
        """Invoke a resource and pay with x402 if required.

        For a matching open attempt, reuse the saved payment unless the chain
        shows it expired unused. In that case the call can make a new payment.
        """
        return _run(self.ainvoke, resource, input)

    async def ainvoke(self, resource: str, input: dict[str, Any] | None = None) -> InvokeResult:
        """Async form of `invoke`"""
        url = f"{self._base}/api/resources/{quote(resource, safe='')}/invoke"
        data = {} if input is None else input
        try:
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            call = _call_id(self._payer.lower(), self._base, resource, data)
        except (TypeError, ValueError, RecursionError):
            raise AgentCommerceError("INPUT_INVALID", "Input is not valid JSON data; nothing was sent") from None

        # Parallel identical calls can leave several open attempts
        checked = [(attempt, await self._check(attempt)) for attempt in self._find_open(call)]
        kept = [(attempt, status) for attempt, status in checked if status != "unpaid"]
        if kept:
            # Prefer a payment the chain already used, because resending another one could complete a second purchase
            attempt, status = min(kept, key=lambda pair: pair[1] != "paid")
            self._allow_resend(attempt, status)
            return self._repeat(attempt, status, await self._send("POST", url, body, attempt=attempt))

        payment = _Payment(self, resource, call)
        try:
            response = await self._send("POST", url, body, payment=payment)
            if payment.attempt:
                settled = (_header(response, "PAYMENT-RESPONSE") or {}).get("success")
                # Close on delivery, rejection or confirmed settlement, even if the backend failed
                if response.status_code == 402 or settled is True or (response.is_success and settled is not False):
                    self._close(payment.attempt)
            return self._finish(response, payment.attempt)
        finally:
            if payment.attempt:
                self._awaited.discard(payment.attempt.id)

    def _finish(self, response: httpx.Response, attempt: Attempt | None) -> InvokeResult:
        """Return the result or raise an error tied to the signed `attempt`, if any"""
        status = response.status_code
        settled = _header(response, "PAYMENT-RESPONSE") or {}
        attempt_id = attempt.id if attempt else None
        if status == 402 or settled.get("success") is False:
            # The x402 transport handles the initial challenge; a final 402 rejects the payment.
            # Failed settlement on another status (ACG uses 502) may still complete on chain.
            required = _header(response, "PAYMENT-REQUIRED") or {}
            reason = settled.get("errorReason") or required.get("error")
            reason = reason if isinstance(reason, str) and _REASON.fullmatch(reason) else None
            if status == 402:
                code = _gateway_code(response)
                detail = (f": {code}" if code else "") + (f" ({reason})" if reason else "")
                raise AgentCommerceError("PAYMENT_FAILED", f"The gateway refused the payment{detail}")
            notes = ", ".join(note for note in (reason, _transaction(settled)) if note)
            detail = f" ({notes})" if notes else ""
            raise AgentCommerceError(
                "PAYMENT_FAILED",
                f"Settlement not confirmed{detail}; the payment may still complete on chain, repeat the call to check",
                attempt_id=attempt_id,
            )
        if response.is_success:
            body: Any = response.text
            if "json" in response.headers.get("content-type", ""):
                try:
                    body = response.json()
                except ValueError:
                    pass
            redelivered = response.headers.get("idempotent-replayed") == "true"
            return InvokeResult(status, body, _header(response, "PAYMENT-RESPONSE"), redelivered)
        if attempt is None:
            raise _backend_error(response)
        if settled.get("success") is not True:
            raise _backend_error(response, _MAYBE_SENT, attempt_id)
        # With `upfront`, ACG can settle the payment before the backend fails
        tx = _transaction(settled)
        raise _backend_error(response, "; the payment was settled" + (f" ({tx})" if tx else ""))

    # Payment attempts

    def check_attempt(self, attempt_id: str) -> AttemptStatus | None:
        """Check an open payment through `rpc_urls` without contacting the gateway.

        Return None if the attempt isn't open. An `unpaid` result closes the
        attempt and releases the reservation for the original UTC day.
        """
        return _run(self.acheck_attempt, attempt_id)

    async def acheck_attempt(self, attempt_id: str) -> AttemptStatus | None:
        """Asynchronous version of `check_attempt`"""
        attempt = self._attempts.get(attempt_id)
        return await self._check(attempt) if attempt else None

    def _find_open(self, call: str) -> list[Attempt]:
        # Look for earlier payments that match this call and can be resent
        try:
            attempts = list(self._attempts.values())
        except Exception:  # noqa: BLE001 - a custom store can raise anything
            raise AgentCommerceError("PAYMENT_FAILED", "Payment attempts could not be read; nothing was sent") from None
        return [a for a in attempts if a.call == call and a.id not in self._awaited]

    def _allow_resend(self, attempt: Attempt, status: AttemptStatus) -> None:
        """Hold back a payment that could still settle if the current settings would not allow it"""
        limit = min(self._max_per_call, self._max_per_day)
        if attempt.network in self._networks and attempt.amount <= limit:
            return
        # A used or expired payment cannot charge the buyer, and the gateway may still have its result
        if status == "paid" or time.time() >= attempt.expires_at:
            return
        raise AgentCommerceError(
            "PAYMENT_UNRESOLVED",
            "The earlier payment for this call is outside the current networks or limits; nothing was sent, "
            "repeat the call after the payment expires",
            attempt_id=attempt.id,
        )

    def _repeat(self, attempt: Attempt, status: AttemptStatus, response: httpx.Response) -> InvokeResult:
        """Handle the reply to a saved payment without signing a new one"""
        settled = (_header(response, "PAYMENT-RESPONSE") or {}).get("success")
        if response.is_success and settled is not False:
            self._close(attempt)
            return self._finish(response, attempt)
        # ACG refuses a saved payment with 402 or 409; another status can come from a proxy and says nothing about it
        refused = response.status_code in (402, 409) and "retry-after" not in response.headers
        paid = settled is True or (refused and status == "paid")
        # Without an RPC URL, warn once if the gateway refuses an expired payment, then close the attempt
        lost = refused and attempt.network not in self._rpc_urls and time.time() >= attempt.expires_at
        if paid or lost:
            self._close(attempt)
            fate = "was settled" if paid else "may have been charged"
            raise AgentCommerceError(
                "PAYMENT_UNRESOLVED",
                f"The earlier payment for this call {fate}, but its result is not available; "
                "a new call makes a new payment",
            )
        raise AgentCommerceError(
            "PAYMENT_UNRESOLVED",
            "The earlier payment for this call is not confirmed yet, and nothing new was paid; repeat the call later",
            attempt_id=attempt.id,
        )

    def _close(self, attempt: Attempt, unpaid: bool = False) -> None:
        # Only the caller that removes the attempt can release its reservation
        try:
            if self._attempts.pop(attempt.id, None) is not None and unpaid:
                self._store.add(attempt.day, -attempt.amount)
        except Exception:  # noqa: BLE001 - a custom store can raise anything
            _LOG.warning("Payment attempt %s could not be closed", attempt.id)

    async def _check(self, attempt: Attempt) -> AttemptStatus:
        status = await self._chain_status(attempt)
        if status == "unpaid":
            self._close(attempt, unpaid=True)
        return status

    async def _chain_status(self, attempt: Attempt) -> AttemptStatus:
        url = self._rpc_urls.get(attempt.network)
        if url is None:
            return "unknown"

        async def rpc(method: str, *params: Any) -> Any:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            return (await self._send("POST", url, body)).json()["result"]

        async def nonce_used(block: str) -> bool:
            data = _AUTHORIZATION_STATE + attempt.payer[2:].lower().rjust(64, "0") + attempt.id[2:]
            used = await rpc("eth_call", {"to": attempt.asset, "data": data}, block)
            if not re.fullmatch(r"0x0{63}[01]", used):
                raise ValueError("unexpected contract answer")
            return used.endswith("1")

        try:
            if int(await rpc("eth_chainId"), 16) != int(attempt.network.split(":")[1]):
                return "unknown"
            finalized = await rpc("eth_getBlockByNumber", "finalized", False)
            if await nonce_used("latest"):
                return "paid"
            if int(finalized["timestamp"], 16) < attempt.expires_at:
                return "pending"
            # Another node may have answered `latest` from an older block. Only the state of the finalized block
            # proves that the payment expired unused.
            return "paid" if await nonce_used(hex(int(finalized["number"], 16))) else "unpaid"
        except (AgentCommerceError, ValueError, KeyError, TypeError):
            return "unknown"

    async def _send(
        self,
        method: str,
        url: str,
        body: bytes | None = None,
        payment: _Payment | None = None,
        attempt: Attempt | None = None,
    ) -> httpx.Response:
        """Use `payment` to handle a new 402 challenge or `attempt` to resend a saved payment"""
        # Disable connection retries in the default transport to avoid replaying payments
        inner = _Bounded(self._transport or httpx.AsyncHTTPTransport(retries=0))
        transport = inner if payment is None else x402_httpx_transport(payment.client, inner)
        headers = {} if body is None else {"Content-Type": "application/json"}
        if attempt:
            headers["PAYMENT-SIGNATURE"] = attempt.payment
        try:
            async with httpx.AsyncClient(transport=transport, timeout=_TIMEOUT) as http:
                return await http.request(method, url, content=body, headers=headers)
        except (PaymentError, ResponseBodyTooLargeError, httpx.HTTPError) as exc:
            # Unwrap PaymentError to classify transport and offer-selection failures
            cause = exc.__cause__ if isinstance(exc, PaymentError) and exc.__cause__ else exc
            raise (payment.failure(cause) if payment else _unreachable(attempt)) from None


def _pricing(raw: dict[str, Any]) -> dict[str, Any]:
    pricing = raw.get("pricing")
    return pricing if isinstance(pricing, dict) else {}


def _transaction(settled: dict[str, Any]) -> str | None:
    transaction = settled.get("transaction")
    return f"tx {transaction}" if isinstance(transaction, str) and _TX.fullmatch(transaction) else None


def _backend_error(response: httpx.Response, note: str = "", attempt_id: str | None = None) -> AgentCommerceError:
    code = _gateway_code(response)
    suffix = f" ({code})" if code else ""
    return AgentCommerceError(
        "BACKEND_ERROR",
        f"Gateway returned HTTP {response.status_code}{suffix}{note}",
        response.status_code,
        attempt_id,
    )

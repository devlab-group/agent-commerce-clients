"""Conformance runner: every config, discovery and invocation scenario, sync and async"""

import asyncio
import base64
import json
import logging
import re
import time
from decimal import Decimal

import httpx
import pytest
from agent_commerce_client import AgentCommerceClient, AgentCommerceError, MemorySpendStore
from agent_commerce_client import client as core
from helpers import DAY, SUITE, Gateway, build_config, fixture

PATHS = ["sync", "async"]
# The expectation keys this runner checks; a scenario with another key must not pass unchecked
DISCOVERY_KEYS = {"tools", "toolNames", "needsApproval", "skipped", "error"}
STEP_KEYS = {"requests", "signatures", "payment", "result", "error", "openAttempts", "spentAfter"}
INVOCATION_KEYS = {"requests", "signatures", "signedOffer", "paymentIdentifier", "result", "error", "spentAfter"}


def make_client(scenario, gateway, monkeypatch):
    monkeypatch.setattr(core, "_today", lambda: DAY)
    store = MemorySpendStore()
    client = AgentCommerceClient(
        **build_config(scenario["config"], spend_store=store, transport=httpx.MockTransport(gateway))
    )
    return client, store


def call(path, client, method, *args):
    # Run the sync form, or the async form on a fresh event loop
    if path == "sync":
        return getattr(client, method)(*args)
    return asyncio.run(getattr(client, "a" + method)(*args))


def public(tool):
    return {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_schema,
        "paid": tool.paid,
        "needsApproval": tool.needs_approval,
    }


def micro(decimal_string):
    return int(Decimal(decimal_string) * 1_000_000)


@pytest.mark.parametrize("scenario", SUITE["config"], ids=lambda s: s["name"])
def test_config(scenario):
    config = build_config(scenario["config"])
    if scenario["expect"] == "ok":
        AgentCommerceClient(**config)
    else:
        with pytest.raises((ValueError, TypeError)):
            AgentCommerceClient(**config)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("scenario", SUITE["discovery"], ids=lambda s: s["name"])
def test_discovery(scenario, path, monkeypatch, caplog):
    if "resources" in scenario:
        responses = [{"status": 200, "body": fixture(scenario["resources"])}]
    else:
        responses = [scenario["response"]]
    gateway = Gateway(responses)
    client, _ = make_client(scenario, gateway, monkeypatch)
    expect = scenario["expect"]
    assert set(expect) <= DISCOVERY_KEYS
    assert set(scenario) <= {"name", "config", "resources", "response", "expect"}

    with caplog.at_level(logging.WARNING, logger="agent_commerce_client"):
        if "error" in expect:
            with pytest.raises(AgentCommerceError) as raised:
                call(path, client, "list_tools")
            assert raised.value.code == expect["error"]["code"]
            assert raised.value.status == expect["error"].get("status")
            assert raised.value.message.startswith(f"{raised.value.code}: ")
            assert len(gateway.requests) == 1
            return
        tools = call(path, client, "list_tools")

    assert len(gateway.requests) == 1
    assert gateway.requests[0].method == "GET"
    assert str(gateway.requests[0].url) == SUITE["defaults"]["gatewayUrl"] + "/api/resources"
    if "tools" in expect:
        assert [public(t) for t in tools] == expect["tools"]
    if "toolNames" in expect:
        assert [t.name for t in tools] == expect["toolNames"]
    if "needsApproval" in expect:
        assert {t.name: t.needs_approval for t in tools} == expect["needsApproval"]
    if "skipped" in expect:
        warned = [
            r.getMessage() for r in caplog.records if r.name == "agent_commerce_client" and r.levelno == logging.WARNING
        ]
        # One warning per skipped id, in gateway order, each naming its id in double quotes
        assert len(warned) == len(expect["skipped"])
        for message, skipped in zip(warned, expect["skipped"]):
            assert f'"{skipped}"' in message


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("scenario", SUITE["invocations"], ids=lambda s: s["name"])
def test_invocation(scenario, path, monkeypatch):
    gateway = Gateway(scenario["responses"])
    client, store = make_client(scenario, gateway, monkeypatch)
    if "spentToday" in scenario:
        store.add(DAY, micro(scenario["spentToday"]))
    expect = scenario["expect"]
    invoked = scenario["call"]
    assert set(expect) <= INVOCATION_KEYS
    assert set(scenario) <= {"name", "config", "spentToday", "call", "responses", "expect"}

    if "error" in expect:
        with pytest.raises(AgentCommerceError) as raised:
            call(path, client, "invoke", invoked["resource"], invoked["input"])
        assert raised.value.code == expect["error"]["code"]
        assert raised.value.status == expect["error"].get("status")
        # The message starts with the code, stays short and does not echo the backend body or any key
        assert raised.value.message.startswith(f"{raised.value.code}: ")
        assert str(raised.value) == raised.value.message
        assert len(raised.value.message) < 200
        assert SUITE["testSignerPrivateKey"][2:] not in str(raised.value)
        for part in expect["error"].get("messageContains", []):
            assert part in raised.value.message
        for part in expect["error"].get("messageExcludes", []):
            assert part not in raised.value.message
    else:
        result = call(path, client, "invoke", invoked["resource"], invoked["input"])
        assert result.status == expect["result"]["status"]
        assert result.body == expect["result"]["body"]
        assert result.redelivered is False
        payment = expect["result"]["payment"]
        assert result.payment == (None if payment is None else fixture(payment))

    # No request past the scripted responses, and the counts the scenario expects
    assert len(gateway.requests) == expect["requests"]
    assert len(gateway.signatures) == expect["signatures"]
    assert all(
        r.method == "POST" and r.url.path == f"/api/resources/{invoked['resource']}/invoke" for r in gateway.requests
    )
    assert all(json.loads(r.content) == invoked["input"] for r in gateway.requests)
    if "signedOffer" in expect:
        signed = json.loads(base64.b64decode(gateway.signatures[0].headers["payment-signature"]))
        offer = signed["accepted"]
        assert {k: offer[k] for k in expect["signedOffer"]} == expect["signedOffer"]
    if "paymentIdentifier" in expect:
        # The gateway refuses a payment that changes any declared field, therefore only the id may be new
        declared = fixture(scenario["responses"][0]["paymentRequired"])["extensions"]["payment-identifier"]
        signed = json.loads(base64.b64decode(gateway.signatures[0].headers["payment-signature"]))
        echoed = signed["extensions"]["payment-identifier"]
        payment_id = echoed["info"].pop("id", None)
        assert echoed == declared
        if expect["paymentIdentifier"]:
            assert re.fullmatch(r"[A-Za-z0-9_-]{16,128}", payment_id)
        else:
            assert payment_id is None
    assert store.add(DAY, 0) == micro(expect["spentAfter"])


START = 1_767_268_800
RPC = "https://rpc.example.com"
FINALIZED = "0x64"


def rpc_result(chain, request, payment):
    """Mock the RPC calls for `payment` and reject unexpected methods or parameters"""
    if chain is None or chain.get("networkError"):
        raise httpx.ConnectError("connection refused", request=request)
    question = json.loads(request.content)
    authorization = payment["payload"]["authorization"]
    data = "0xe94a0102" + authorization["from"][2:].lower().rjust(64, "0") + authorization["nonce"][2:]
    finalized = {"number": FINALIZED, "timestamp": hex(START + chain.get("finalizedAfter", 0))}
    block = question["params"][-1] if question["method"] == "eth_call" else None
    assert block in (None, "latest", FINALIZED)
    used = chain.get("used", False)
    if block == FINALIZED:
        used = chain.get("usedAtFinalized", used)
    if used is None:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "no state"}})
    params, result = {
        "eth_chainId": ([], hex(chain.get("chainId", 84532))),
        "eth_getBlockByNumber": (["finalized", False], finalized),
        "eth_call": (
            [{"to": payment["accepted"]["asset"], "data": data}, block],
            "0x" + str(int(used)).rjust(64, "0"),
        ),
    }[question["method"]]
    assert question["params"] == params
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("scenario", SUITE["attempts"], ids=lambda s: s["name"])
def test_attempts(scenario, path, monkeypatch):
    sent = gateway = chain = None

    def handler(request):
        if str(request.url).rstrip("/") == RPC:
            return rpc_result(chain, request, json.loads(base64.b64decode(sent)))
        return gateway(request)

    monkeypatch.setattr(core, "_today", lambda: DAY)
    store, attempts, now = MemorySpendStore(), {}, START
    monkeypatch.setattr(time, "time", lambda: now)

    def start(changes):
        config = {**scenario["config"], **changes}
        shared = {"spend_store": store, "attempt_store": attempts, "transport": httpx.MockTransport(handler)}
        return AgentCommerceClient(**build_config(config, **shared))

    client = start({})
    for step in scenario["steps"]:
        expect = step["expect"]
        assert set(expect) <= STEP_KEYS
        assert set(step) <= {"after", "config", "call", "rpc", "responses", "expect"}
        if "config" in step:
            client = start(step["config"])
        now += step.get("after", 0)
        gateway, chain = Gateway(step["responses"]), step.get("rpc")

        invoked = step["call"]
        if "error" in expect:
            error = expect["error"]
            with pytest.raises(AgentCommerceError) as raised:
                call(path, client, "invoke", invoked["resource"], invoked["input"])
            assert (raised.value.code, raised.value.status) == (error["code"], error.get("status"))
            assert raised.value.message.startswith(f"{raised.value.code}: ")
            assert len(raised.value.message) < 200
            assert all(part in raised.value.message for part in error.get("messageContains", []))
            assert not any(part in raised.value.message for part in error.get("messageExcludes", []))
            assert raised.value.attempt_id in attempts if error["attemptId"] else raised.value.attempt_id is None
        else:
            result = call(path, client, "invoke", invoked["resource"], invoked["input"])
            expected = expect["result"]
            assert (result.status, result.body) == (expected["status"], expected["body"])
            assert result.payment == fixture(expected["payment"])
            assert result.redelivered is expected.get("redelivered", False)

        assert len(gateway.requests) == expect["requests"]
        assert len(gateway.signatures) == expect["signatures"]
        if gateway.signatures:
            header = gateway.signatures[0].headers["payment-signature"]
            assert (header == sent) == (expect["payment"] == "same")
            sent = header
        assert len(attempts) == expect["openAttempts"]
        assert store.add(DAY, 0) == micro(expect["spentAfter"])

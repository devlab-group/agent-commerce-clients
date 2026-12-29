"""Check that repeating a call after a lost reply charges the buyer only once on a live network"""

import time

import httpx
import pytest
from acg_e2e import Stack, enabled
from agent_commerce_client import AgentCommerceClient, AgentCommerceError

pytestmark = [enabled, pytest.mark.e2e]


class LosesReplies(httpx.AsyncBaseTransport):
    """Send every request but drop replies to signed requests while `losing` is true"""

    losing = True

    async def handle_async_request(self, request):
        async with httpx.AsyncHTTPTransport() as real:
            response = await real.handle_async_request(request)
            await response.aread()
        if self.losing and "payment-signature" in request.headers:
            raise httpx.ReadError("connection lost", request=request)
        return response


def test_a_lost_reply_is_charged_once_when_the_call_is_repeated():
    stack, wire, attempts = Stack(), LosesReplies(), {}
    client = AgentCommerceClient(
        **stack.client_kwargs(),
        transport=wire,
        attempt_store=attempts,
        rpc_urls={stack.network: stack.rpc_url},
    )
    before = stack.balance()
    with pytest.raises(AgentCommerceError) as lost:
        client.invoke(stack.resource, {})
    assert lost.value.code == "GATEWAY_UNREACHABLE"
    # Allow time for the public RPC node to report the used nonce
    deadline = time.monotonic() + 20
    while (status := client.check_attempt(lost.value.attempt_id)) != "paid" and time.monotonic() < deadline:
        time.sleep(1)
    assert status == "paid"

    wire.losing = False
    # Expect the stored result if the gateway can redeliver it, or PAYMENT_UNRESOLVED otherwise
    try:
        outcome = client.invoke(stack.resource, {}).status
    except AgentCommerceError as error:
        outcome = error.code
    assert outcome in (200, "PAYMENT_UNRESOLVED")
    assert attempts == {}
    assert stack.wait_for_balance(before - stack.price) == before - stack.price
    print(f"\nE2E lost reply: repeat gave {outcome}, balance {before} -> {before - stack.price}")

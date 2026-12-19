import asyncio
import pytest
from django.urls import re_path
from channels.testing import WebsocketCommunicator
from channels.routing import URLRouter

from vm_manager.test_utils import (
    create_user,
    create_quota,
    create_node,
    create_container,
)

pytestmark = pytest.mark.django_db


def build_auth_app(user, route):
    # Minimal auth middleware to inject the test user into scope
    class FakeAuthMiddleware:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            scope = dict(scope)
            scope["user"] = user
            return await self.app(scope, receive, send)

    return FakeAuthMiddleware(URLRouter(route))


async def drain_until(comm: WebsocketCommunicator, predicate, timeout=2.0):
    """
    Drain incoming events until predicate(event_dict) returns True
    or timeout expires. Returns the matched event or last received.
    """
    end = asyncio.get_event_loop().time() + timeout
    last = None
    while asyncio.get_event_loop().time() < end:
        try:
            data = await asyncio.wait_for(comm.receive_json_from(), timeout=0.5)
        except asyncio.TimeoutError:
            continue
        last = data
        if predicate(data):
            return data
    return last


def test_ai_consumer_with_mocked_agent_streams_and_updates_quota(monkeypatch):
    # Arrange DB objects outside the event loop to avoid sync ORM from async context
    user = create_user(username="mocked_agent_user", password="secret")
    create_quota(user=user, ai_use_per_day=3)
    node = create_node()
    container = create_container(user=user, node=node, container_id="vm-mocked-1")

    import ai_services.ai_consumers as ai_consumers
    from ai_services.minicode.frontends.pipeline import TokenUsage

    async def fake_run_pipeline(
        query, messages, on_chunk, on_start_chunking, on_finish_chunking, **kwargs
    ):
        chunks = ["Hola", " mundo", "!"]
        await on_start_chunking()
        for text in chunks:
            await on_chunk(text)
        answer = "".join(chunks)
        await on_finish_chunking(answer)
        return [
            *messages,
            {"role": "user", "content": query},
            {"role": "assistant", "content": answer},
        ], TokenUsage(model="gpt-mocked")

    monkeypatch.setattr(ai_consumers, "run_pipeline", fake_run_pipeline, raising=True)

    # Patch static DB helpers to avoid cross-thread issues and to simulate quota decrease
    remaining = 3

    async def fake_get_quota(user_id):
        return object(), remaining

    async def fake_reserve(user, query, container):
        nonlocal remaining
        remaining -= 1
        return 1

    async def fake_set_quota(log_id, response, token_usage):
        assert log_id == 1 and response == "Hola mundo!"

    async def fake_get_container_simple(pk):
        return container

    async def fake_user_owns_container(pk, user_pk):
        return True

    # Conversation storage talks to the VM via ai_services.conversations; stub it
    # so the consumer stays hermetic (no real VM round-trips).
    monkeypatch.setattr(ai_consumers.convo, "list_conversation_ids", lambda c: [])
    monkeypatch.setattr(ai_consumers.convo, "get_current_id", lambda u, c: None)
    monkeypatch.setattr(
        ai_consumers.convo,
        "load_snapshot",
        lambda c, cid: ai_consumers.convo.Snapshot([]),
    )

    def _fake_write_conversation(c, cid, messages, *, previous):
        return "saved"

    monkeypatch.setattr(
        ai_consumers.convo, "write_conversation", _fake_write_conversation
    )
    monkeypatch.setattr(ai_consumers.convo, "set_current_id", lambda u, c, cid: None)

    monkeypatch.setattr(
        ai_consumers.AIConsumer, "_get_quota", staticmethod(fake_get_quota)
    )
    monkeypatch.setattr(
        ai_consumers.AIConsumer, "_reserve_turn", staticmethod(fake_reserve)
    )
    monkeypatch.setattr(
        ai_consumers.AIConsumer, "_finish_turn", staticmethod(fake_set_quota)
    )
    monkeypatch.setattr(
        ai_consumers.AIConsumer,
        "_get_container_simple",
        staticmethod(fake_get_container_simple),
    )
    monkeypatch.setattr(
        ai_consumers.AIConsumer,
        "_user_owns_container",
        staticmethod(fake_user_owns_container),
    )

    # Build ASGI app
    route = [re_path(r"^ws/ai/(?P<pk>\d+)/$", ai_consumers.AIConsumer.as_asgi())]
    app = build_auth_app(user, route)

    async def _main():
        # Connect
        communicator = WebsocketCommunicator(app, f"/ws/ai/{container.pk}/")
        connected, _ = await communicator.connect()
        assert connected is True

        evt = await drain_until(communicator, lambda e: e.get("event") == "connected")
        assert evt and evt.get("event") == "connected"
        assert isinstance(evt.get("ai_uses_left_today"), int)
        uses_initial = evt["ai_uses_left_today"]

        # Send a message to trigger the flow
        await communicator.send_json_to({"text": "hola"})

        # Expect placeholder
        start_evt = await drain_until(
            communicator, lambda e: e.get("event") == "start_text"
        )
        assert start_evt and start_evt.get("event") == "start_text"

        placeholder = await drain_until(
            communicator,
            lambda e: e.get("event") == "text" and e.get("content") == "...",
        )
        assert placeholder and placeholder.get("content") == "..."

        # Then a new start_text for streaming
        start_stream = await drain_until(
            communicator, lambda e: e.get("event") == "start_text"
        )
        assert start_stream and start_stream.get("event") == "start_text"

        # Streamed chunks from FakeAgent via on_chunk
        ch1 = await drain_until(
            communicator,
            lambda e: e.get("event") == "text" and "Hola" in e.get("content", ""),
        )
        assert ch1 and "Hola" in ch1.get("content", "")

        ch2 = await drain_until(
            communicator,
            lambda e: e.get("event") == "text" and "mundo" in e.get("content", ""),
        )
        assert ch2 and "mundo" in ch2.get("content", "")

        ch3 = await drain_until(
            communicator,
            lambda e: e.get("event") == "text" and "!" in e.get("content", ""),
        )
        assert ch3 and "!" in ch3.get("content", "")

        # Finish event from on_finish
        finish_evt = await drain_until(
            communicator, lambda e: e.get("event") == "finish_text"
        )
        assert finish_evt and finish_evt.get("event") == "finish_text"

        # Memory should be sent and include the assistant message
        memory_evt = await drain_until(
            communicator, lambda e: e.get("event") == "memory_data"
        )
        assert memory_evt and isinstance(memory_evt.get("memory"), list)
        # Last message should be our assistant text
        assert memory_evt["memory"][-1]["role"] == "assistant"
        assert memory_evt["memory"][-1]["content"] == "Hola mundo!"

        # Quota updated event
        evt2 = await drain_until(communicator, lambda e: e.get("event") == "connected")
        assert evt2 and evt2.get("event") == "connected"
        assert evt2["ai_uses_left_today"] == uses_initial - 1

        await communicator.disconnect()

    asyncio.run(_main())

"""Exercise real Channels dispatch, quota rows and the sync/async bridge offline."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

import pytest
from asgiref.sync import async_to_sync
from django.db import connection, connections

from ai_services import ai_consumers as consumers
from ai_services.ai_consumers import AIConsumer
from ai_services.minicode.config import Config
from ai_services.minicode.frontends import pipeline
from ai_services.minicode.events import (
    AssistantTextStart,
    AssistantTextDelta,
    AssistantTextEnd,
)
from ai_services.minicode.storage import StorageError
from internal_config.models import AIUsageLog
from vm_manager.test_utils import create_container
from channels.testing import WebsocketCommunicator

pytestmark = pytest.mark.django_db(transaction=True)


def test_last_use_reserved_once_across_tabs():
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent quota admission requires row locks")
    c = create_container()
    user = c.user
    user.quota.ai_use_per_day = 1
    user.quota.save()
    barrier = Barrier(2, timeout=6)

    def submit():
        try:
            barrier.wait()
            return async_to_sync(AIConsumer._reserve_turn)(user, "hello", c)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        submissions = [pool.submit(submit) for _ in range(2)]
        assert sum(future.result() is not None for future in submissions) == 1
    assert AIUsageLog.objects.count() == 1


def test_websocket_and_usage_log_real_turn(monkeypatch):
    c = create_container()
    user = c.user
    saved = []

    def write(container, cid, messages, *, previous):
        assert previous == "old"
        saved.append(messages)
        return "new"

    def load(container, cid):
        return consumers.convo.Snapshot([{"role": "user", "content": "past"}], "old")

    monkeypatch.setattr(consumers.convo, "load_snapshot", load)
    monkeypatch.setattr(consumers.convo, "write_conversation", write)
    listing = Mock(return_value=[1])
    monkeypatch.setattr(consumers.convo, "list_conversation_ids", listing)
    model = Mock()

    def stream(messages, tools):
        assert messages[-1]["content"] == "hello"
        yield AssistantTextStart()
        yield AssistantTextDelta("answer")
        yield AssistantTextEnd()
        return {
            "content": "answer",
            "tool_calls": [],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        }

    model.stream = stream
    monkeypatch.setattr(pipeline, "LLM", lambda config: model)
    monkeypatch.setattr(
        pipeline,
        "_build_config",
        lambda obj, check: Config("", "", "actual", check_vm_request=check),
    )

    async def run():
        socket = WebsocketCommunicator(AIConsumer.as_asgi(), "/ws/ai/")
        socket.scope.update(user=user, url_route={"kwargs": {"pk": c.pk}})
        assert (await socket.connect())[0]

        async def until_ready():
            received = []
            for _ in range(30):
                msg = await socket.receive_json_from(timeout=4)
                received.append(msg)
                if msg["event"] == "connected":
                    return received
            raise AssertionError("No ready event")

        try:
            before = await until_ready()
            await socket.send_json_to({"text": "hello"})
            after = await until_ready()
            assert (
                after[-1]["ai_uses_left_today"] == before[-1]["ai_uses_left_today"] - 1
            )
            assert (
                after[-2]["event"] == "memory_data" and after[-2]["memory"] == saved[0]
            )
            assert after[0] == {"event": "user_index", "index": 1}
            assert saved[0][-1]["content"] == "answer"
        finally:
            await socket.disconnect()

    async_to_sync(run)()
    listing.assert_called_once()
    model.close.assert_called_once()
    log = AIUsageLog.objects.get(user=user)
    assert (log.response, log.total_tokens, log.model_used) == ("answer", 5, "actual")


async def test_disconnect_while_streaming_cancels_pending_turn(monkeypatch):
    c = AIConsumer()
    c.user = Mock()
    c.container_obj = Mock()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def respond(query):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(c, "_respond", respond)
    await c.receive_json({"text": "hello"})
    await asyncio.wait_for(started.wait(), 2)
    await c.disconnect(1000)
    assert stopped.is_set() and c.turn is not None and c.turn.cancelled()


async def test_rejected_save_never_switches_or_clears_history(monkeypatch):
    c = AIConsumer()
    c.user = Mock()
    c.container_obj = Mock()
    c.messages = [{"role": "user", "content": "keep"}]
    sent = []

    async def send(data):
        sent.append(data)

    monkeypatch.setattr(c, "send_json", send)
    from unittest.mock import AsyncMock

    monkeypatch.setattr(c, "_get_quota", AsyncMock(return_value=(object(), 2)))
    monkeypatch.setattr(consumers.convo, "list_conversation_ids", lambda _: [1])
    monkeypatch.setattr(
        consumers.convo,
        "write_conversation",
        Mock(side_effect=StorageError("save failed")),
    )
    await c.receive_json({"action": "new_conversation"})
    await c.receive_json({"text": "/clear"})
    assert c.conversation_id == 1 and c.messages[0]["content"] == "keep"
    assert [e["event"] for e in sent] == ["error", "error", "connected"]
    assert sent[-1]["ai_uses_left_today"] == 2


def test_history_remains_readable_at_zero_uses(monkeypatch):
    c = create_container()
    user = c.user
    user.quota.ai_use_per_day = 0
    user.quota.save()
    monkeypatch.setattr(consumers.convo, "list_conversation_ids", lambda c: [1])
    monkeypatch.setattr(
        consumers.convo,
        "load_snapshot",
        lambda *args: consumers.convo.Snapshot(
            [{"role": "user", "content": "past"}], "v"
        ),
    )
    model = Mock()
    monkeypatch.setattr(consumers, "run_pipeline", model)

    async def run():
        socket = WebsocketCommunicator(AIConsumer.as_asgi(), "/ws/ai/")
        socket.scope.update(user=user, url_route={"kwargs": {"pk": c.pk}})
        assert (await socket.connect())[0]
        try:
            events = [await socket.receive_json_from() for _ in range(5)]
            assert (
                events[1]["content"] == "past" and events[-1]["ai_uses_left_today"] == 0
            )
            await socket.send_json_to({"text": "question"})
            events = [await socket.receive_json_from() for _ in range(4)]
            assert (
                events[-1]["event"] == "connected"
                and events[-1]["ai_uses_left_today"] == 0
            )
        finally:
            await socket.disconnect()

    async_to_sync(run)()
    model.assert_not_called()
    assert not AIUsageLog.objects.filter(user=user).exists()

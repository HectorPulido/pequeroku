from __future__ import annotations
import logging
import asyncio
from contextlib import suppress
from typing import Any, cast
from django.db import DatabaseError, transaction
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.contrib.auth.models import User

from vm_manager.models import ResourceQuota, Container
from internal_config.models import AIUsageLog
from pequeroku.mixins import ContainerAccessMixin

from .minicode.frontends.pipeline import (
    run_pipeline,
    agent,
    TokenUsage,
)
from .minicode.frontends.timeline import history_events, wire_event
from .minicode.prompts import INIT_PROMPT
from . import conversations as convo

logger = logging.getLogger(__name__)

# Messages in OpenAI format (role/content/tool_calls/tool), exactly as the minicode
# engine produces and consumes them; persisted verbatim in the VM's files.
OpenAIChatMessage = dict[str, Any]


def _as_int(value: object) -> int | None:
    try:
        if isinstance(value, (bool, float)):
            return None
        n = int(cast(Any, value))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n > 0 else None


def _as_int_nonneg(value: object) -> int | None:
    """Like ``_as_int`` but accepts 0 (memory indices / ordinals are 0-based)."""
    try:
        if isinstance(value, (bool, float)):
            return None
        n = int(cast(Any, value))
    except (TypeError, ValueError, OverflowError):
        return None
    return n if n >= 0 else None


def _is_renderable_turn(msg: "OpenAIChatMessage") -> bool:
    """Whether ``send_history`` surfaces this message as a chat bubble.

    User/assistant turns with non-empty text and no ``tool_calls``. Tool messages
    and tool-call-only assistant turns are internal trace. Kept in ONE place so the
    history replay and the fork-by-ordinal fallback enumerate identically.
    """
    if not isinstance(msg, dict):
        return False
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return False
    if msg.get("tool_calls"):
        return False
    content = msg.get("content") or ""
    return isinstance(content, str) and bool(content.strip())


def _history_events(memory: "list[OpenAIChatMessage]") -> list[dict[str, Any]]:
    return list(history_events(memory))


def _memory_index_for_user_ordinal(
    memory: "list[OpenAIChatMessage]", ordinal: int
) -> int | None:
    """Map the Nth rendered user bubble (0-based) to its index in stored memory.

    Uses the same filter as ``send_history`` so the client's bubble ordinal and the
    server's memory index always agree.
    """
    if ordinal < 0:
        return None
    seen = -1
    for i, msg in enumerate(memory):
        if _is_renderable_turn(msg) and msg.get("role") == "user":
            seen += 1
            if seen == ordinal:
                return i
    return None


class AIConsumer(AsyncJsonWebsocketConsumer, ContainerAccessMixin):
    """Thin WebSocket consumer: authorization, client/model init, streaming.

    The model loop and tool execution live in minicode.
    """

    # Conversations live INSIDE the user's VM, one JSON file per conversation
    # under /app/.pequenin/ (see ai_services.conversations). All VM I/O goes
    # through ``convo`` (shared with the REST endpoint); here we just wrap the
    # database-aware adapters and bind them to self.container_obj.

    @staticmethod
    @database_sync_to_async
    def _get_quota(user_id: int):
        quota = (
            ResourceQuota.objects.select_related("user")
            .filter(user_id=user_id, active=True)
            .first()
        )
        return (quota, quota.ai_uses_left_today()) if quota else (None, None)

    @staticmethod
    @database_sync_to_async
    @transaction.atomic
    def _reserve_turn(user, query, container):
        # Serialize admission per user, not per tab. Never hold the lock over I/O.
        quota = (
            ResourceQuota.objects.select_for_update()
            .filter(user=user, active=True)
            .first()
        )
        if not quota or quota.ai_uses_left_today() <= 0:
            return None
        return AIUsageLog.objects.create(user=user, container=container, query=query).pk

    @staticmethod
    @database_sync_to_async
    def _finish_turn(log_id, response, usage: TokenUsage):
        AIUsageLog.objects.filter(pk=log_id).update(
            response=response,
            model_used=usage.model or agent.model,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
        )

    async def _vm(self, fn, *args, **kwargs):
        # Do not queue slow VM requests on Channels' single ORM thread.
        return await database_sync_to_async(fn, thread_sensitive=False)(
            self.container_obj, *args, **kwargs
        )

    async def _load(self, cid, *, listed=False):
        snapshot = await self._vm(convo.load_snapshot, cid)
        if listed and snapshot.revision is None:
            raise convo.StorageError("Conversation unavailable. Please reload.")
        self.conversation_id = cid
        self.messages = snapshot.messages
        self.revision = snapshot.revision

    async def _save(self, cid, messages, *, new=False):
        revision = await self._vm(
            convo.write_conversation,
            cid,
            messages,
            previous=None if new else self.revision,
        )
        self.conversation_id = cid
        self.messages = messages
        self.revision = revision

    async def _list_conversation_ids(self):
        return await self._vm(convo.list_conversation_ids)

    async def _get_current_id(self):
        return await database_sync_to_async(convo.get_current_id)(
            self.user, self.container_obj
        )

    async def _set_current_id(self, cid):
        await database_sync_to_async(convo.set_current_id)(
            self.user, self.container_obj, cid
        )

    async def _send_conversations(self, current, ids=None):
        if ids is None:
            ids = await self._list_conversation_ids()
        await self.send_json(
            {
                "event": "conversations",
                "conversations": sorted(set(ids) | {current}),
                "current": current,
            }
        )

    async def send_history(self, memory: list[OpenAIChatMessage]):
        # Replay the full timeline — text turns AND the tool_call/tool_result/todos
        # steps — so a reloaded conversation looks exactly like it did live. User
        # turns carry their stored-memory index so the client can fork at this exact
        # message later without recounting. See ``history_events``.
        for event in history_events(memory):
            await self.send_json(event)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.messages: list[OpenAIChatMessage] = []
        self.user: User | None = None
        self.user_pk: int = -1
        self.container_pk: int = -1
        self.container_obj: Container | None = None
        self.conversation_id: int = 1
        self.revision = None
        self.turn: asyncio.Task | None = None

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._cancel()

    async def connect(self):
        self.user = cast(User | None, cast(object | None, self.scope.get("user", None)))

        if not self.user or self.user.is_anonymous:
            await self.close(code=4401)
            return

        await self.accept()

        self.user_pk = cast(int, self.user.pk)
        quota, ai_uses_left_today = await self._get_quota(self.user_pk)
        # History and conversation management remain available at zero daily uses.
        if quota is None or ai_uses_left_today is None:
            await self.send_json({"event": "start_text"})
            await self.send_json(
                {
                    "event": "text",
                    "content": "You have no available quota for today, try it tomorrow...",
                }
            )
            await self.send_json({"event": "finish_text"})
            await self.send_json(
                {"event": "connected", "ai_uses_left_today": ai_uses_left_today}
            )
            await self.close(code=4401)
            return

        self.container_pk = cast(
            int, self.scope.get("url_route", {}).get("kwargs", {}).get("pk", -1)
        )
        try:
            allowed = await self._user_owns_container(self.container_pk, self.user_pk)
            if not allowed:
                await self.close(code=4403)
                return
        except DatabaseError:
            await self.close(code=1011)
            return

        self.container_obj = await self._get_container_simple(self.container_pk)
        if not self.container_obj:
            await self.close(code=4404)
            return

        # Resume the last-used conversation (or the first one that exists, or a
        # fresh #1 if none) and replay its history.
        ids = await self._list_conversation_ids()
        current = await self._get_current_id()
        if current is None or current not in ids:
            current = ids[0] if ids else 1
        try:
            await self._load(current, listed=current in ids)
        except convo.StorageError as exc:
            await self.send_json({"event": "error", "message": str(exc)})
            await self.close(code=1011)
            return

        await self.send_history(self.messages)
        await self._send_conversations(current, ids)

        await self.send_json(
            {"event": "connected", "ai_uses_left_today": ai_uses_left_today}
        )

    async def _handle_action(self, action: str, content: dict[str, Any]) -> None:
        """Conversation management commands (do not consume AI quota)."""
        if not self.container_obj:
            return

        if action == "list_conversations":
            await self._send_conversations(self.conversation_id)
            return

        ids = await self._list_conversation_ids()
        if action in ("new_conversation", "fork_conversation"):
            cid = await self._new_conversation(action, content, ids)
            if cid is None:
                return
        elif action in ("switch_conversation", "delete_conversation"):
            cid = _as_int(content.get("id"))
            if cid not in ids:
                return
            if action == "delete_conversation":
                if not await self._vm(convo.delete_conversation, cid):
                    raise convo.StorageError("The VM did not confirm deletion.")
                ids.remove(cid)
                if cid != self.conversation_id:
                    await self._send_conversations(self.conversation_id, ids)
                    return
                cid = ids[0] if ids else 1
            await self._load(cid, listed=cid in ids)
        else:
            return
        await self._set_current_id(cid)
        await self.send_json({"event": "clear"})
        await self.send_history(self.messages)
        await self._send_conversations(cid, ids)

    async def _new_conversation(self, action, content, ids):
        messages = []
        if action == "fork_conversation":
            # Fork the exact history shown in this tab, not another tab's later edits.
            index = _fork_index(content, self.messages)
            if index is None:
                return
            messages = self.messages[:index]
        cid = max(ids, default=0) + 1
        if cid > 2147483647:
            raise convo.StorageError("Conversation ID limit reached.")
        await self._save(cid, messages, new=True)
        return cid

    async def _ready(self):
        _, remaining = await self._get_quota(self.user_pk)
        await self.send_json({"event": "connected", "ai_uses_left_today": remaining})

    async def _cancel(self):
        if self.turn and not self.turn.done():
            self.turn.cancel()
            with suppress(asyncio.CancelledError):
                await self.turn

    async def receive_json(self, content, **kwargs):
        if not isinstance(content, dict) or not self.container_obj or not self.user:
            return
        action = content.get("action")
        if action == "cancel":
            await self._cancel()
            await self._ready()
            return
        if self.turn and not self.turn.done():
            await self.send_json(
                {"event": "info", "message": "A turn is already running."}
            )
            return
        try:
            if action:
                await self._handle_action(action, content)
                return
            text = content.get("text")
            if not isinstance(text, str) or not text[:3000].strip():
                return
            if text == "/clear":
                await self._save(self.conversation_id, [])
                await self.send_json({"event": "clear"})
                await self._send_text("Memory clear...")
                return
            self.turn = asyncio.create_task(
                self._run_turn(INIT_PROMPT if text == "/init" else text[:3000])
            )
        except convo.StorageError as exc:
            await self.send_json({"event": "error", "message": str(exc)})
            if not action:
                # The client waits for clear or connected to re-enable input.
                await self._ready()

    async def _run_turn(self, query):
        try:
            await self._respond(query)
        except convo.StorageError as exc:
            await self.send_json({"event": "error", "message": str(exc)})
            await self._ready()
        except Exception as exc:
            logger.warning("Agent request failed (%s)", type(exc).__name__)
            await self.send_json(
                {"event": "error", "message": "Unable to finish this turn."}
            )
            await self.close(code=1011)

    async def _send_text(self, text):
        await self.send_json({"event": "start_text"})
        await self.send_json({"event": "text", "content": text})
        await self.send_json({"event": "finish_text"})

    async def _respond(self, user_text):
        log_id = await self._reserve_turn(self.user, user_text, self.container_obj)
        if log_id is None:
            await self._send_text(
                "You have no available quota for today, try it tomorrow..."
            )
            await self._ready()
            return

        async def on_tool_call(tool: str, **kwargs: dict[str, Any]):
            await self._send_text(f"Using {tool}...")

        async def on_start_chunk():
            await self.send_json({"event": "start_text"})

        async def on_chunk(chunk: str):
            await self.send_json({"event": "text", "content": chunk})

        async def on_finish(response: str):
            await self.send_json({"event": "finish_text"})

        async def on_event(payload: dict[str, Any]):
            await self.send_json(wire_event(payload))

        # The user turn will be appended to memory at this index (run_pipeline adds
        # it to the end of the current history); hand it to the client so it can
        # later fork at this exact message without recounting.
        await self.send_json({"event": "user_index", "index": len(self.messages)})

        await self._send_text("...")

        check_vm_access = self.scope.get("check_vm_access")

        async def check_access():
            return check_vm_access is None or await check_vm_access(fresh=True)

        # Process LLM
        messages, token_usage = await run_pipeline(
            query=user_text,
            messages=self.messages,
            container_obj=self.container_obj,
            on_chunk=on_chunk,
            on_tool_call=on_tool_call,
            on_start_chunking=on_start_chunk,
            on_finish_chunking=on_finish,
            on_event=on_event,
            **({"check_access": check_access} if check_vm_access is not None else {}),
        )

        await self._finish_turn(log_id, messages[-1]["content"], token_usage)
        if not await check_access():
            return
        await self._save(self.conversation_id, messages)
        await self.send_json(
            {
                "event": "memory_data",
                "memory": self.messages,
                "conversation": self.conversation_id,
            }
        )
        await self._ready()

    async def disconnect(self, code):
        await self._cancel()


def _fork_index(content, messages):
    index = _as_int_nonneg(content.get("index"))
    if index is None:
        ordinal = _as_int_nonneg(content.get("user_ordinal"))
        if ordinal is not None:
            index = _memory_index_for_user_ordinal(messages, ordinal)
    if index is None or index >= len(messages) or messages[index].get("role") != "user":
        return None
    return index

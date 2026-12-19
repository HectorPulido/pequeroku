"""Adapter for Pequeroku's *Agent integration contract* (Django Channels).

It is just another frontend of the minicode core: instead of painting to a
terminal, it maps the agent's event stream to the async callbacks the
``AIConsumer`` expects. The symbols the consumer imports:

    from ai_services.minicode.frontends.pipeline import (
        run_pipeline, agent, TokenUsage, _synth_command, _cap,
    )

- ``run_pipeline(...)``  — runs ONE full turn and returns ``(messages, TokenUsage)``.
- ``agent``             — object with ``.model`` (only for the usage log).
- ``_synth_command`` / ``_cap`` — shared so history replay (``send_history``) can
  rebuild the persisted tool timeline using the SAME command synthesis and output
  cap as the live event stream below, keeping live and replayed steps identical.

SYNC ↔ ASYNC BRIDGE
The minicode core is synchronous (sync OpenAI client, tools that do HTTP to the
VM), and the contract is async. We run the agent's generator in a thread
(``asyncio.to_thread``) — that is where ALL the blocking work lives (OpenAI, VM
calls, Django ORM). We forward the first delta immediately, batch bursts of
text and flush before structured events. Waiting for each delivery with
``run_coroutine_threadsafe`` preserves order and bounds pending callbacks.

CREDENTIALS
Read from the DB's ``Config`` table (openai_api_key / openai_api_url /
openai_model). The read happens inside the worker thread, never on the event loop.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import ExitStack, closing
from threading import Event
from time import monotonic

from django.db import close_old_connections
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ..agent import Agent
from ..config import Config
from ..custom_tools import discover_custom_tools, CUSTOM_TOOLS_DIR
from ..mcp import discover_mcp_tools
from ..project import load_project_doc, list_manifests
from ..skills import discover_skills, SKILLS_DIR
from ..events import (
    AssistantTextDelta,
    AssistantTextEnd,
    AssistantTextStart,
    ToolCallStarted,
    Usage,
)
from .timeline import payload, _synth_command as _synth_command, _cap as _cap
from ..llm import LLM
from ..session import Session


# --------------------------------------------------------------------------- #
# Token-usage type (compatible with what the consumer expects: integer
# attributes prompt_tokens / completion_tokens / total_tokens + add_usage).
# --------------------------------------------------------------------------- #
@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    model: str = ""

    def add_usage(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.prompt_tokens + other.prompt_tokens,
            self.completion_tokens + other.completion_tokens,
            self.total_tokens + other.total_tokens,
            self.model or other.model,
        )


# --------------------------------------------------------------------------- #
# Credentials / the ``agent`` symbol
# --------------------------------------------------------------------------- #
_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_MODEL = "gpt-4o"


def _read_ai_config() -> dict[str, str]:
    """Read credentials/model from the Config table (SYNC; call from a thread)."""
    from internal_config.models import Config as DjangoConfig

    return DjangoConfig.get_config_values(
        ["openai_api_key", "openai_api_url", "openai_model"]
    )


class _AgentInfo:
    """The contract's ``agent`` object: it only needs ``.model`` (for the usage log)."""

    @property
    def model(self) -> str:
        try:
            return _read_ai_config().get("openai_model") or _DEFAULT_MODEL
        except Exception:
            return _DEFAULT_MODEL


agent = _AgentInfo()


def _build_config(container_obj: Any, check_vm_request=None) -> Config:
    """Build minicode's Config with DB credentials + the container.

    SYNC (touches the ORM and container attributes): must run in the worker thread.
    It also loads the VM's project context (AGENTS.md and skills) ONCE per turn;
    ``build_system`` then only concatenates what is already loaded (no I/O per step).
    """
    cfg = _read_ai_config()
    config = Config(
        api_key=cfg.get("openai_api_key") or "",
        base_url=cfg.get("openai_api_url") or _DEFAULT_BASE_URL,
        model=cfg.get("openai_model") or _DEFAULT_MODEL,
        workdir="/app",
    )
    config.container = container_obj
    config.check_vm_request = check_vm_request
    # Project context (best-effort: a VM failure must never bring the turn down).
    try:
        config.project_doc = load_project_doc(config)
    except Exception:
        config.project_doc = None
    manifests = list_manifests(config, SKILLS_DIR, CUSTOM_TOOLS_DIR)
    try:
        config.skills = discover_skills(config, manifests)
    except Exception:
        config.skills = []
    # MCP: connect to remote servers declared in /app/.pequenin/mcp.json and expose
    # their tools for this turn (best-effort; a bad server never breaks the turn).
    try:
        config.mcp_tools = discover_mcp_tools(config)
    except Exception:
        config.mcp_tools = []
    # Custom tools defined in /app/.pequenin/tools/ (run inside the VM).
    try:
        config.custom_tools = discover_custom_tools(config, manifests)
    except Exception:
        config.custom_tools = []
    return config


def _final_messages(session: Session, fallback: str) -> list[dict]:
    """Return the history, guaranteeing that ``messages[-1]`` is the final assistant
    with a NON-empty string ``content`` (the consumer requires it for the log)."""
    out = list(session.messages)
    last = out[-1] if out else None
    ok = (
        last is not None
        and last.get("role") == "assistant"
        and isinstance(last.get("content"), str)
        and last["content"].strip()
        and not last.get("tool_calls")
    )
    if not ok:
        out.append({"role": "assistant", "content": fallback})
    return out


logger = logging.getLogger(__name__)


async def _deliver(callback, *args, **kwargs):
    """Presentation failures never trigger a retry of a tool or a model request."""
    try:
        await callback(*args, **kwargs)
    except Exception as exc:
        logger.warning("Agent callback failed (%s)", type(exc).__name__)


@dataclass
class _Bridge:
    loop: asyncio.AbstractEventLoop
    stopped: Event
    usage: TokenUsage
    on_chunk: Callable
    on_tool_call: Callable
    on_start: Callable
    on_finish: Callable
    on_event: Callable | None
    check_access: Callable | None

    waiting: Any = None
    unfinished: str = ""

    def stop(self):
        self.stopped.set()
        waiting = self.waiting
        if waiting is not None:
            waiting.cancel()

    def wait(self, coro):
        if self.stopped.is_set() or self.loop.is_closed():
            coro.close()
            return False
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        self.waiting = future
        try:
            if self.stopped.is_set():
                future.cancel()
            return future.result()
        finally:
            self.waiting = None

    def allowed(self):
        if self.stopped.is_set():
            return False
        if self.check_access is not None:
            ok = self.wait(self.check_access())
            if not ok:
                self.stopped.set()
        return not self.stopped.is_set()

    def send(self, callback, *args, **kwargs):
        if callback and not self.stopped.is_set():
            self.wait(_deliver(callback, *args, **kwargs))

    def structured(self, event):
        data = payload(event)
        if data is None:
            return
        if isinstance(event, Usage):
            self.usage.prompt_tokens += event.prompt_tokens
            self.usage.completion_tokens += event.completion_tokens
            self.usage.total_tokens += event.total_tokens
        if isinstance(event, ToolCallStarted):
            self.send(self.on_tool_call, event.name, command=data["command"])
        self.send(self.on_event, data)

    def checkpoint(self, event):
        # A generator resumes inside the tool, so check *after* its callbacks.
        self.structured(event)
        return not isinstance(event, ToolCallStarted) or self.allowed()

    def _flush(self, pending):
        if pending:
            self.send(self.on_chunk, "".join(pending))
            pending.clear()

    def consume(self, events):
        # Preserve the first token and every event boundary. Bursts are bounded
        # by count and arrival time, with synchronous backpressure on delivery.
        block: list[str] | None = None
        pending: list[str] = []
        last = 0.0

        try:
            for event in events:
                if self.stopped.is_set():
                    break
                if isinstance(event, AssistantTextDelta):
                    if block is None:
                        block = []
                        self.send(self.on_start)
                    block.append(event.text)
                    pending.append(event.text)
                    now = monotonic()
                    if len(block) == 1 or len(pending) >= 32 or now - last >= 0.016:
                        self._flush(pending)
                        last = now
                    continue
                self._flush(pending)
                if isinstance(event, AssistantTextStart):
                    block = []
                    self.send(self.on_start)
                elif isinstance(event, AssistantTextEnd):
                    self.send(self.on_finish, "".join(block or []))
                    block = None
                elif not self.checkpoint(event):
                    break
        finally:
            self._flush(pending)
            if block is not None:
                self.unfinished = "".join(block)
                self.send(self.on_finish, self.unfinished)


def _close(resource):
    close = getattr(resource, "close", None)
    if close:
        try:
            close()
        except Exception as exc:
            logger.warning("Agent cleanup failed (%s)", type(exc).__name__)


def _drive(container, session, bridge):
    """One worker owns the DB connection, all transports and the generator."""
    try:
        with ExitStack() as cleanup:
            cleanup.callback(close_old_connections)
            if not bridge.allowed():
                return
            config = _build_config(container, bridge.allowed)
            bridge.usage.model = config.model
            cleanup.callback(
                lambda: _close(
                    getattr(getattr(config, "_vm_client", None), "session", None)
                )
            )
            for client in {
                id(t._client): t._client
                for t in config.mcp_tools
                if hasattr(t, "_client")
            }.values():
                cleanup.callback(_close, client)
            if bridge.stopped.is_set():
                return
            llm = LLM(config)
            cleanup.callback(_close, llm)
            with closing(Agent(config, llm, session=session).run()) as events:
                bridge.consume(events)
            if (
                not bridge.stopped.is_set()
                and not session.messages[-1].get("content", "").strip()
            ):
                bridge.send(bridge.on_start)
                bridge.send(bridge.on_chunk, "(no response)")
                bridge.send(bridge.on_finish, "(no response)")
    except Exception as exc:
        # Provider exceptions can contain request headers or the prompt.
        if bridge.stopped.is_set():
            return
        logger.warning("Agent turn failed (%s)", type(exc).__name__)
        err = "Error running the agent. The response could not be completed."
        bridge.send(bridge.on_start)
        bridge.send(bridge.on_chunk, err)
        bridge.send(bridge.on_finish, err)
        session.sanitize()
        if bridge.unfinished:
            session.add_assistant(bridge.unfinished, [])
        session.add_assistant(err, [])


async def run_pipeline(
    query: str,
    messages: list[dict],
    container_obj: Any,
    on_chunk: Callable[[str], Awaitable[None]],
    on_tool_call: Callable[..., Awaitable[None]],
    on_start_chunking: Callable[[], Awaitable[None]],
    on_finish_chunking: Callable[[str], Awaitable[None]],
    on_event: Callable[[dict], Awaitable[None]] | None = None,
    check_access: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[list[dict], TokenUsage]:
    """Stream one turn in order. Cancellation prevents subsequent model and tool calls."""
    session = Session()
    session.messages = [m for m in (messages or []) if isinstance(m, dict)]
    session.add_user(query)
    bridge = _Bridge(
        asyncio.get_running_loop(),
        Event(),
        TokenUsage(),
        on_chunk,
        on_tool_call,
        on_start_chunking,
        on_finish_chunking,
        on_event,
        check_access,
    )
    try:
        await asyncio.to_thread(_drive, container_obj, session, bridge)
    finally:
        bridge.stop()
    return _final_messages(session, "(no response)"), bridge.usage

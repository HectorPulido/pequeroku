"""Conversation state + persistent memory + self-repair.

Stores the messages in the exact format the OpenAI-style API understands
(``role``/``content``/``tool_calls``/``tool``), which is what gets sent back to the
model on each turn of the loop. Persisting and re-reading this history is precisely
what lets the model "see" the results of its tools on the next step.

Memory: if ``memory_path`` is set, ``save()`` dumps the conversation to a JSON
file. When starting in the same workdir, ``load()`` restores it.

Resilience: ``sanitize()`` repairs broken histories (an assistant with
``tool_calls`` lacking its answering ``tool``), which would otherwise make the API
return 400 on EVERY subsequent call.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

_ABORTED = "Tool execution was interrupted; no result was produced."


class Session:
    def __init__(self, memory_path: Optional[str] = None) -> None:
        # Messages in OpenAI format (excluding the system, which is prepended each turn).
        self.messages: list[dict] = []
        # Task list managed by the todowrite tool.
        self.todos: list[dict] = []
        self.memory_path = memory_path

    # -- mutations -------------------------------------------------------
    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def add_assistant(self, content: str, tool_calls: list[dict]) -> None:
        msg: dict = {"role": "assistant", "content": content or ""}
        if tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]},
                }
                for tc in tool_calls
            ]
        self.messages.append(msg)

    def add_tool_result(self, tool_call_id: str, content: str) -> None:
        self.messages.append(
            {"role": "tool", "tool_call_id": tool_call_id, "content": content}
        )

    def last_assistant_text(self) -> str:
        for m in reversed(self.messages):
            if m["role"] == "assistant" and m.get("content"):
                return m["content"]
        return ""

    # -- resilience ------------------------------------------------------
    def sanitize(self) -> None:
        """Ensure each ``assistant`` with ``tool_calls`` is followed by one ``tool``
        per id, and drop orphan ``tool`` messages. Idempotent.
        """
        repaired: list[dict] = []
        msgs = self.messages if isinstance(self.messages, list) else []
        pending = {}
        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            text = msg.get("content")
            if role == "tool":
                tid = msg.get("tool_call_id")
                if isinstance(tid, str) and tid in pending and isinstance(text, str):
                    pending.pop(tid)["content"] = text
                continue
            pending.clear()
            if role not in ("user", "assistant", "system", "developer"):
                continue
            normalized = {
                "role": role,
                "content": text if isinstance(text, str) else "",
            }
            calls = msg.get("tool_calls")
            if role == "assistant" and isinstance(calls, list):
                _pair_calls(calls, normalized, pending)
            if normalized["content"] or pending:
                repaired.append(normalized)
                repaired.extend(pending.values())
        self.messages = repaired

    # -- persistence -----------------------------------------------------
    def save(self) -> None:
        if not self.memory_path:
            return
        self.sanitize()
        try:
            Path(self.memory_path).write_text(
                json.dumps(
                    {"messages": self.messages, "todos": self.todos}, ensure_ascii=False
                ),
                encoding="utf-8",
            )
        except Exception:
            pass  # memory is best-effort; it must never bring the agent down

    @classmethod
    def load(cls, memory_path: str) -> "Session":
        s = cls(memory_path=memory_path)
        try:
            data = json.loads(Path(memory_path).read_text(encoding="utf-8"))
            s.messages = data.get("messages", []) or []
            s.todos = data.get("todos", []) or []
            s.sanitize()
        except Exception:
            pass
        return s


def _pair_calls(calls, normalized, pending):
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            continue
        tid = call.get("id")
        fn = call["function"]
        if (
            not isinstance(tid, str)
            or not tid
            or tid in pending
            or not isinstance(fn.get("name"), str)
        ):
            continue
        args = fn.get("arguments")
        if isinstance(args, dict):
            args = json.dumps(args, ensure_ascii=False)
        if not isinstance(args, str):
            continue
        normalized.setdefault("tool_calls", []).append(
            {
                "id": tid,
                "type": "function",
                "function": {"name": fn["name"], "arguments": args},
            }
        )
        pending[tid] = {
            "role": "tool",
            "tool_call_id": tid,
            "content": _ABORTED,
        }

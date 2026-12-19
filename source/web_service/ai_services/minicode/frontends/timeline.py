"""Shared, side-effect-free rendering for stored and streaming tool events."""

import json

from ..events import (
    Error,
    Info,
    SubagentFinished,
    SubagentStarted,
    ToolCallStarted,
    ToolResult,
    TodosUpdated,
    Usage,
)

# Cap for free-form text fields forwarded to the UI (tool output, subagent prompt),
# so a huge command output doesn't blow up the websocket frame.
_EVENT_TEXT_CAP = 4000


def _cap(text: object, limit: int = _EVENT_TEXT_CAP) -> str:
    s = "" if text is None else str(text)
    return s if len(s) <= limit else s[:limit] + "\n…[truncated]"


def _synth_command(name: str, args: dict) -> str:
    """Compact text for ``on_tool_call`` (the frontend renders it as context)."""
    if name == "bash":
        return str(args.get("command", ""))
    if name == "process":
        return (
            f"process {args.get('action', 'status')} {args.get('job_id', '')}".strip()
        )
    if name == "read_memories":
        return "read_memories"
    if name in ("save_memory", "edit_memory", "delete_memory"):
        return f"{name} {args.get('id', '')}".strip()
    for key in ("filePath", "pattern", "path", "url", "search_query"):
        if key in args:
            return f"{name} {args[key]}"
    if name == "task":
        return f"task:{args.get('subagent_type', 'general')} {args.get('description', '')}".strip()
    if name == "todowrite":
        return f"todowrite ({len(args['todos']) if isinstance(args.get('todos'),list) else 0} items)"
    return name


def todo_items(args):
    todos = args.get("todos")
    return [t for t in todos if isinstance(t, dict)] if isinstance(todos, list) else []


def payload(event):
    """The structured wire contract for a single non-text event."""
    fields: dict[str, object]
    match event:
        case ToolCallStarted(name=name, args=args):
            args = args if isinstance(args, dict) else {}
            fields = dict(
                type="tool_call",
                name=name,
                args=args,
                command=_synth_command(name, args),
            )
        case ToolResult(name=name, output=output):
            fields = dict(type="tool_result", name=name, output=_cap(output))
        case TodosUpdated(todos=todos):
            fields = dict(type="todos", todos=todos)
        case SubagentStarted(agent_type=kind, prompt=prompt):
            fields = dict(
                type="subagent_started", agent_type=kind, prompt=_cap(prompt, 1000)
            )
        case SubagentFinished(agent_type=kind):
            fields = dict(type="subagent_finished", agent_type=kind)
        case Info(message=message):
            fields = dict(type="info", message=message)
        case Error(message=message):
            fields = dict(type="error", message=message)
        case Usage():
            fields = dict(
                type="usage",
                prompt_tokens=event.prompt_tokens,
                completion_tokens=event.completion_tokens,
                total_tokens=event.total_tokens,
            )
        case _:
            return None
    return {**fields, "depth": event.depth}


def wire_event(data):
    return {
        "event": data.get("type", "agent_event"),
        **{k: v for k, v in data.items() if k != "type"},
    }


def _replay(event):
    data = wire_event(payload(event))
    data.pop("depth", None)
    return data


def history_events(memory):
    """Only pair results from the immediately following group, never across turns."""
    for index, msg in enumerate(memory):
        if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
            continue
        user = msg["role"] == "user"
        content = msg.get("content")
        if (
            isinstance(content, str)
            and content.strip()
            and not (user and msg.get("tool_calls"))
        ):
            start = {"event": "start_text", "role": msg["role"]}
            if user:
                start["index"] = index
            yield start
            yield {"event": "text", "content": content}
            yield {"event": "finish_text"}
        calls = msg.get("tool_calls")
        if user or not isinstance(calls, list):
            continue
        yield from _replay_calls(calls, _results(memory, index))


def _results(memory, index):
    results = {}
    for i in range(index + 1, len(memory)):
        result = memory[i]
        if not isinstance(result, dict) or result.get("role") != "tool":
            break
        results[str(result.get("tool_call_id"))] = result.get("content") or ""
    return results


def _replay_calls(calls, results):
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            continue
        fn = call["function"]
        name = fn.get("name") or "tool"
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, RecursionError):
                args = {}
        if not isinstance(args, dict):
            args = {}
        yield _replay(ToolCallStarted(name, args))
        if (
            name == "todowrite"
            and isinstance(args.get("todos"), list)
            and len(todo_items(args)) == len(args["todos"])
        ):
            yield _replay(TodosUpdated(todo_items(args)))
        tid = call.get("id")
        if tid is not None and str(tid) in results:
            yield _replay(ToolResult(name, results[str(tid)]))

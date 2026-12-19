"""Conversation storage for the AI assistant — lives INSIDE the user's VM.

Each conversation is a JSON file under ``/app/.pequenin/`` named
``ai_memory_<id>.json`` (``{"messages": [...]}``) — the VM holds the content. The
pointer to the *active* conversation is NOT in the VM: it lives in the DB
(``AIMemory.current_conversation`` per user+container) so it is durable across a
VM reset/rebuild and known without hitting the VM. This module is the one place
that talks to both, shared by the WebSocket consumer (async, via
``sync_to_async``) and the REST endpoint (sync).

Snapshot reads and writes signal failures to the editor. The read-only REST
listing retains its best-effort behavior. Callers run VM I/O off the event loop.

NOTE: a workspace "reset" wipes everything under ``/app`` except
readme.txt/config.json, so conversations are cleared on reset / VM rebuild.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
import shlex
from typing import Any, cast

from vm_manager.models import Container
from vm_manager.vm_client import VMServiceClient, VMPaths
from .minicode.storage import StorageError, digest, publish
from internal_config.models import AIMemory

logger = logging.getLogger(__name__)

MEMORY_DIR = "/app/.pequenin"
_NAME_RE = re.compile(r"^ai_memory_(\d+)\.json$")


def memory_path(conversation_id: int) -> str:
    return f"{MEMORY_DIR}/ai_memory_{int(conversation_id)}.json"


def _service(container: Container) -> VMServiceClient:
    return VMServiceClient(cast(Any, container.node))


@dataclass
class Snapshot:
    messages: list[dict]
    revision: str | None = None


def load_snapshot(container: Container, conversation_id: int) -> Snapshot:
    """A missing file allows create-only. Corrupt or failed reads cannot be saved."""
    try:
        result = _service(container).read_file(
            str(container.container_id), memory_path(conversation_id)
        )
        if result.get("found") is False:
            return Snapshot([])
        text = result["content"]
        if result.get("found") is not True or not isinstance(text, str):
            raise ValueError
        messages = json.loads(text)["messages"]
        if not isinstance(messages, list) or not all(
            isinstance(m, dict) for m in messages
        ):
            raise ValueError
        return Snapshot(messages, digest(text))
    except Exception as exc:
        raise StorageError("The VM conversation could not be read.") from exc


def write_conversation(
    container: Container,
    conversation_id: int,
    messages: list[dict],
    *,
    previous: str | None = None,
) -> str:
    try:
        text = json.dumps(
            {"messages": messages},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return publish(
            _service(container),
            str(container.container_id),
            memory_path(conversation_id),
            text,
            previous,
        )
    except Exception as exc:
        raise StorageError(
            "Save not confirmed. Reload the conversation before retrying."
        ) from exc


def list_conversation_ids(container: Container) -> list[int]:
    ids: list[int] = []
    try:
        entries = _service(container).list_dirs(
            cast(str, container.container_id),
            VMPaths(paths=[MEMORY_DIR], depth=1),
        )
        if isinstance(entries, list):
            for e in entries:
                name = e.get("name", "") if isinstance(e, dict) else ""
                m = _NAME_RE.fullmatch(name) if isinstance(name, str) else None
                if m and len(m.group(1)) <= 10 and 0 < int(m.group(1)) <= 2147483647:
                    ids.append(int(m.group(1)))
    except Exception as exc:
        logger.warning("list failed: %s", exc)
    return sorted(set(ids))


def read_conversation(container: Container, conversation_id: int) -> list[dict]:
    try:
        return load_snapshot(container, conversation_id).messages
    except StorageError:
        logger.warning(
            "Conversation read failed for VM %s",
            container.pk if hasattr(container, "pk") else "?",
        )
        return []


def get_current_id(user: Any, container: Container) -> int | None:
    """Active conversation pointer — stored in the DB (durable), not the VM."""
    try:
        row = AIMemory.objects.filter(user=user, container=container).first()
    except Exception as exc:
        logger.warning("get_current_id failed: %s", exc)
        return None
    if not row:
        return None
    n = int(row.current_conversation or 0)
    return n if n > 0 else None


def set_current_id(user: Any, container: Container, conversation_id: int) -> None:
    try:
        AIMemory.objects.update_or_create(
            user=user,
            container=container,
            defaults={"current_conversation": int(conversation_id)},
        )
    except Exception as exc:
        logger.warning("set_current_id failed: %s", exc)


def delete_conversation(container: Container, conversation_id: int) -> bool:
    try:
        path = memory_path(conversation_id)
        result = _service(container).execute_sh(
            cast(str, container.container_id), f"rm -f {shlex.quote(path)}"
        )
        return result.get("ok") is True and result.get("exit_code") in (None, 0)
    except Exception as exc:
        logger.warning(
            "Could not delete conversation %s (%s)", conversation_id, type(exc).__name__
        )
        return False


def next_conversation_id(container: Container) -> int:
    ids = list_conversation_ids(container)
    return (max(ids) + 1) if ids else 1


def list_with_current(user: Any, container: Container) -> dict:
    """Convenience for the REST endpoint: ids (from the VM) + the active id (DB)."""
    ids = list_conversation_ids(container)
    current = get_current_id(user, container)
    if current is None or current not in ids:
        current = ids[0] if ids else 1
    if current not in ids:
        ids = sorted(set(ids + [current]))
    return {"conversations": ids, "current": current}

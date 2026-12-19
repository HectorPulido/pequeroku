"""Bidirectional terminal. Only the event loop writes to the websocket."""

import asyncio
import logging
import socket
import threading
from collections import deque
from contextlib import suppress

import paramiko
from fastapi import WebSocket

from models import VMRecord
from .ssh_cache import generate_console

logger = logging.getLogger(__name__)
_MAX_INFLIGHT = 32
_RECV_CHUNK = 32768
_MAX_FRAME = 262144
_MAX_PENDING = 1024 * 1024

# Input consists of keystrokes or a (columns, rows) resize request.
Input = bytes | tuple[int, int]


def _read_frame(chan: paramiko.Channel) -> bytes:
    """Combine buffered redraws without delaying small echoes."""
    data = bytearray(chan.recv(_RECV_CHUNK))
    while data and len(data) < _MAX_FRAME and chan.recv_ready():
        try:
            more = chan.recv(min(_RECV_CHUNK, _MAX_FRAME - len(data)))
        except socket.timeout:
            break
        if not more:
            break
        data.extend(more)
    return bytes(data)


class TTYBridge:
    def __init__(
        self,
        ws: WebSocket,
        vm: VMRecord,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.ws = ws
        self.vm = vm
        self.loop = loop or asyncio.get_running_loop()
        self._closed = threading.Event()
        self._lock = threading.Lock()
        self._chan: paramiko.Channel | None = None
        self._pending: list[Input] = []
        self._pending_size = 0

    def start(self) -> threading.Thread:
        worker = threading.Thread(
            target=self._run, daemon=True, name=f"tty-{self.vm.id}"
        )
        worker.start()
        return worker

    def _run(self) -> None:
        cli = chan = None
        code = 1000
        try:
            cli, chan = generate_console(self.vm)
            with self._lock:
                # A late connection must never replay input after disconnect.
                for item in self._pending:
                    if self._closed.is_set():
                        return
                    self._write(chan, item)
                self._pending.clear()
                self._chan = chan
            self._forward(chan)
        except Exception:
            code = 1011
            if not self._closed.is_set():
                logger.warning(
                    "Terminal disconnected for %s", self.vm.id, exc_info=True
                )
        finally:
            for resource in (chan, cli):
                if resource is not None:
                    with suppress(Exception):
                        resource.close()
            if not self._closed.is_set():
                self.close()
                if not self.loop.is_closed():
                    asyncio.run_coroutine_threadsafe(
                        self.ws.close(code=code), self.loop
                    )

    def _forward(self, chan: paramiko.Channel) -> None:
        inflight = deque()
        while not self._closed.is_set():
            try:
                data = _read_frame(chan)
            except socket.timeout:
                continue
            if not data:
                break
            inflight.append(
                asyncio.run_coroutine_threadsafe(self.ws.send_bytes(data), self.loop)
            )
            while inflight and (inflight[0].done() or len(inflight) >= _MAX_INFLIGHT):
                inflight.popleft().result(timeout=30)
        # Deliver the last output before signaling EOF.
        for sent in inflight:
            sent.result(timeout=30)

    @staticmethod
    def _write(chan: paramiko.Channel, item: Input) -> None:
        if isinstance(item, tuple):
            # Decorated bound method. Pyrefly infers an unbound callable.
            # pyrefly: ignore [missing-argument]
            chan.resize_pty(width=item[0], height=item[1])
        else:
            chan.sendall(item)

    def _submit(self, item: Input) -> None:
        # Serialize writes with the initial drain. Paramiko may block, so this
        # runs off the event loop even when the channel is already available.
        with self._lock:
            if self._closed.is_set():
                return
            if self._chan is None:
                self._pending_size += len(item)
                if self._pending_size > _MAX_PENDING or len(self._pending) >= 4096:
                    raise BufferError("Terminal input queue full")
                self._pending.append(item)
            else:
                self._write(self._chan, item)

    async def send(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = {"ctrlc": b"\x03", "ctrld": b"\x04"}.get(data.strip(), data.encode())
        if data:
            await asyncio.to_thread(self._submit, data)

    async def resize(self, width: int, height: int) -> None:
        await asyncio.to_thread(self._submit, (width, height))

    def close(self) -> None:
        self._closed.set()

import asyncio
import base64
import socket
import threading
from unittest.mock import AsyncMock, Mock, call

import pytest

import main
from implementations import bridge


@pytest.fixture
def terminal(monkeypatch):
    client, channel = Mock(), Mock()
    ws = AsyncMock()
    monkeypatch.setattr(bridge, "generate_console", lambda vm: (client, channel))
    return ws, client, channel


async def finish(worker):
    await asyncio.to_thread(worker.join, 2)
    assert not worker.is_alive()
    await asyncio.sleep(0)


async def test_terminal_orders_buffered_input_and_flushes_last_output(terminal):
    ws, client, channel = terminal
    tty = bridge.TTYBridge(ws, Mock(id="vm"))
    await main._terminal_input(tty, "__RESIZE__invalid")
    await main._terminal_input(tty, base64.b64encode(b"__RESIZE__ 80x24").decode())
    await main._terminal_input(tty, "ctrlc")
    await main._terminal_input(tty, base64.b64encode(b"pwd\n").decode())
    channel.recv.side_effect = [socket.timeout(), b"one", b"two", b""]
    channel.recv_ready.side_effect = [True, False]
    await finish(tty.start())
    assert channel.method_calls[:3] == [
        call.resize_pty(width=80, height=24),
        call.sendall(b"\x03"),
        call.sendall(b"pwd\n"),
    ]
    ws.send_bytes.assert_awaited_once_with(b"onetwo")
    ws.close.assert_awaited_once_with(code=1000)
    channel.close.assert_called_once()
    client.close.assert_called_once()


async def test_disconnect_during_connect_never_replays_input(terminal, monkeypatch):
    ws, client, channel = terminal
    connecting = threading.Event()
    resume = threading.Event()

    def connect(vm):
        connecting.set()
        assert resume.wait(2)
        return client, channel

    monkeypatch.setattr(bridge, "generate_console", connect)
    tty = bridge.TTYBridge(ws, Mock(id="vm"))
    worker = tty.start()
    assert await asyncio.to_thread(connecting.wait, 1)
    await tty.send("whoami\n")
    tty.close()
    resume.set()
    await finish(worker)
    channel.sendall.assert_not_called()
    channel.recv.assert_not_called()
    client.close.assert_called_once()
    ws.close.assert_not_awaited()


async def test_connected_write_failure_is_not_retried_as_text(terminal):
    ws, _, channel = terminal
    tty = bridge.TTYBridge(ws, Mock(id="vm"))
    ready, release = threading.Event(), threading.Event()

    def recv(size):
        ready.set()
        assert release.wait(2)
        return b""

    channel.recv.side_effect = recv
    channel.sendall.side_effect = OSError("closed")
    worker = tty.start()
    try:
        assert await asyncio.to_thread(ready.wait, 1)
        with pytest.raises(OSError):
            await main._terminal_input(tty, "YWJj")
        channel.sendall.assert_called_once_with(b"abc")
    finally:
        tty.close()
        release.set()
        await finish(worker)


async def test_unavailable_console_closes_socket(terminal, monkeypatch):
    ws, _, _ = terminal
    monkeypatch.setattr(bridge, "generate_console", Mock(side_effect=ConnectionError()))
    tty = bridge.TTYBridge(ws, Mock(id="vm"))
    await finish(tty.start())
    ws.close.assert_awaited_once_with(code=1011)


async def test_pending_input_is_bounded(terminal, monkeypatch):
    ws, _, _ = terminal
    monkeypatch.setattr(bridge, "_MAX_PENDING", 3)
    tty = bridge.TTYBridge(ws, Mock(id="vm"))
    await tty.send(b"123")
    with pytest.raises(BufferError):
        await tty.send("4")

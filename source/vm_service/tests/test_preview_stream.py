from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from implementations import preview_proxy as proxy
from models import VMProxyRequest
from routes.vms import _PreviewResponse


@pytest.fixture
def upstream(monkeypatch):
    channel, released = Mock(), Mock()
    client = Mock()
    client.get_transport.return_value.open_channel.return_value = channel

    @contextmanager
    def borrow(vm):
        try:
            yield client
        finally:
            released()

    monkeypatch.setattr(proxy, "borrow_preview", borrow)
    return channel, released


@pytest.mark.parametrize(
    "method,header,writes,expected",
    [
        ("GET", b"Content-Length: 4", [b"ab", b"cdextra"], b"abcd"),
        ("GET", b"Transfer-Encoding: chunked", [b"3\r\nabc\r\n0\r\n\r\n"], b"abc"),
        ("GET", b"Connection: close", [b"abc", b""], b"abc"),
        ("HEAD", b"Content-Length: 4", [], b""),
        ("GET", b"Content-Length: 0", [], b""),
    ],
)
def test_stream_releases_channel_after_body(upstream, method, header, writes, expected):
    channel, released = upstream
    channel.recv.side_effect = [b"HTTP/1.1 200 OK\r\n" + header + b"\r\n\r\n", *writes]
    result = proxy.proxy_request_stream(
        Mock(), VMProxyRequest(target_port=9000, method=method)
    )
    assert result.ok and result.body is not None and result.close is not None
    released.assert_not_called()
    assert b"".join(result.body) == expected
    result.close()
    released.assert_called_once()
    channel.close.assert_called_once()


async def test_disconnect_before_body_starts_releases_channel(upstream):
    channel, released = upstream
    channel.recv.return_value = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"
    result = proxy.proxy_request_stream(Mock(), VMProxyRequest(target_port=9000))
    response = _PreviewResponse(result)
    with pytest.raises(RuntimeError, match="gone"):
        await response(
            {"asgi": {"spec_version": "2.4"}},
            AsyncMock(),
            AsyncMock(side_effect=RuntimeError("gone")),
        )
    released.assert_called_once()
    channel.close.assert_called_once()


def test_preview_route_streams_and_rejects_invalid_ports(client, auth_header, upstream):
    channel, released = upstream
    vm = client.post(
        "/vms/", headers=auth_header, json=dict(vcpus=1, mem_mib=512, disk_gib=5)
    ).json()
    path = f"/vms/{vm['id']}/proxy-stream"
    for port in (0, 22, 65536):
        assert (
            client.post(
                path, headers=auth_header, json={"target_port": port}
            ).status_code
            == 400
        )
    channel.recv.side_effect = [
        b"",
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nX-Test: yes\r\nContent-Length: 3\r\n\r\nabc",
    ]
    assert (
        client.post(path, headers=auth_header, json={"target_port": 9000}).status_code
        == 502
    )
    response = client.post(path, headers=auth_header, json={"target_port": 9000})
    assert response.content == b"abc"
    assert response.headers["x-test"] == "yes"
    assert released.call_count == channel.close.call_count == 2

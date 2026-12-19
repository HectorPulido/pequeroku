"""Tests for the internet tools (web search / fetch) without real network.

``ddgs`` is injected as a fake module; the HTTP session is monkeypatched.
"""

from __future__ import annotations

import sys
import types

from contextlib import nullcontext

from ai_services.minicode.tools import internet

from ai_services.minicode.tools.internet import WebSearchTool, WebReadTool


def test_web_search_formats_results(monkeypatch):
    class FakeDDGS:
        def text(self, query, max_results=5, timeout=5):
            return [
                {"title": "T1", "href": "http://a", "body": "b1"},
                {"title": "T2", "url": "http://b", "body": "b2"},
            ]

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=FakeDDGS))

    out = WebSearchTool().execute({"search_query": "python"}, None)
    assert "T1" in out and "http://a" in out and "b1" in out
    assert "T2" in out and "http://b" in out


def test_web_search_empty_query_is_guarded():
    assert "search_query" in WebSearchTool().execute({"search_query": "  "}, None)


def test_web_search_no_results(monkeypatch):
    class FakeDDGS:
        def text(self, *a, **k):
            return []

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=FakeDDGS))
    assert WebSearchTool().execute({"search_query": "x"}, None) == "No results."


def test_web_search_reports_errors(monkeypatch):
    class FakeDDGS:
        def text(self, *a, **k):
            raise RuntimeError("boom")

    monkeypatch.setitem(sys.modules, "ddgs", types.SimpleNamespace(DDGS=FakeDDGS))
    out = WebSearchTool().execute({"search_query": "x"}, None)
    assert "error" in out.lower() and "boom" in out


def test_web_read_strips_scripts_and_returns_text(monkeypatch):
    html = (
        "<html><head><script>var x=1</script><style>a{}</style></head>"
        "<body><h1>Hi</h1><p>Body text</p></body></html>"
    )

    class FakeResp:
        encoding = "utf-8"

        def iter_content(self, chunk_size):
            yield html.encode()

        def close(self):
            pass

        def raise_for_status(self):
            return None

    session = types.SimpleNamespace(get=lambda *args, **kwargs: FakeResp())
    monkeypatch.setattr(internet, "public_http_session", lambda: nullcontext(session))
    out = WebReadTool().execute({"url": "http://x"}, None)
    assert "Hi" in out and "Body text" in out
    assert "var x=1" not in out  # script content stripped


def test_web_read_reports_errors(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("conn refused")

    monkeypatch.setattr(internet, "public_http_session", boom)
    out = WebReadTool().execute({"url": "http://x"}, None)
    assert "Error" in out and "conn refused" in out


def test_web_read_empty_url_is_guarded():
    assert "url" in WebReadTool().execute({"url": ""}, None)


def test_large_page_stops_streaming_and_closes(monkeypatch):
    from unittest.mock import Mock

    response = Mock()

    def stream(**kwargs):
        yield b"123456"
        raise AssertionError("oversized page was still read")

    response.iter_content = stream
    session = Mock()
    session.get.return_value = response
    monkeypatch.setattr(internet, "_MAX_PAGE_BYTES", 5)
    monkeypatch.setattr(internet, "public_http_session", lambda: nullcontext(session))
    assert "exceeds" in WebReadTool().execute({"url": "https://example.org"}, None)
    response.close.assert_called_once()

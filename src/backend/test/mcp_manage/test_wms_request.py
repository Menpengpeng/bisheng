import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from contextlib import asynccontextmanager

import httpx
import pytest
from starlette.datastructures import Headers

from bisheng.mcp_manage.async_runner import run_mcp_async_task
from bisheng.mcp_manage.clients import streamable
from bisheng.mcp_manage.clients.base import use_wms_user_token_context
from bisheng.mcp_manage.wms_request import REQUEST_ID, read_request, request_context, tool_headers

ID = "1234abcd" * 4


@pytest.mark.parametrize("values", [
    {}, {REQUEST_ID: "0" * 32}, {REQUEST_ID: "bad"}, {"X-WMS-Inventory-Request": ID},
    {REQUEST_ID: ID + " "}, {REQUEST_ID: ID + "," + ID},
])
def test_invalid_headers(values):
    assert read_request(Headers(values)) is None


def test_per_invocation_and_duplicate():
    repeated = [(REQUEST_ID.lower().encode(), ID.encode())] * 2
    assert read_request(Headers(raw=repeated)) is None
    value = json.loads(json.dumps(read_request(Headers({REQUEST_ID: ID.upper()}))))
    assert value == ID
    with request_context(value):
        assert tool_headers() == {REQUEST_ID: ID}
    with request_context([ID, True]):
        assert not tool_headers()
    assert tool_headers() == {}


def test_sync_worker_context_reset():
    async def inspect():
        return tool_headers()

    with pytest.raises(RuntimeError), request_context(ID):
        assert run_mcp_async_task(inspect) == {REQUEST_ID: ID}
        with request_context(None):
            assert not tool_headers()
        raise RuntimeError("cancel")
    assert not run_mcp_async_task(inspect)


def test_execution_and_discovery(monkeypatch):
    @asynccontextmanager
    async def fake(**kwargs):
        await asyncio.sleep(0)
        yield kwargs["headers"], None, None

    monkeypatch.setattr(streamable, "streamablehttp_client", fake)
    base = {"authorization": "discovery", REQUEST_ID.lower(): "stale", "X-Test": "ok"}
    client = streamable.StreamableClient("https://wms.invalid/mcp", headers=base, forwardWmsUserToken=True)
    other = streamable.StreamableClient("https://other.invalid/mcp")

    async def run(one):
        with use_wms_user_token_context(one), request_context(one):
            async with client.get_tool_transport() as (headers, _):
                assert headers == {"Authorization": f"Bearer {one}", "X-Test": "ok", REQUEST_ID: one}
            async with client.get_transport() as (headers, _):
                assert REQUEST_ID not in headers
            async with other.get_tool_transport() as (headers, _):
                assert not headers

    async def check():
        await asyncio.gather(run(ID), run("b" * 32))
        async with client.get_tool_transport() as (headers, _):
            assert headers == {"X-Test": "ok"}
        assert base["authorization"] == "discovery" and base[REQUEST_ID.lower()] == "stale"

    asyncio.run(check())


def test_streamable_http_wire():
    """Exercise the real SDK on loopback, with no live workflow or user credentials."""
    def local_client(**kwargs):
        return httpx.AsyncClient(trust_env=False, **kwargs)

    calls = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in body:
                self.send_response(202)
                self.end_headers()
                return
            if body["method"] == "initialize":
                result = {
                    "protocolVersion": body["params"]["protocolVersion"],
                    "serverInfo": {"name": "local-test", "version": "1"},
                    "capabilities": {"tools": {}},
                }
            elif body["method"] == "tools/list":
                result = {"tools": [{"name": "test_summary", "inputSchema": {"type": "object"}}]}
            else:
                calls.append((self.headers, body))
                result = {"content": [{"type": "text", "text": "ok"}]}
            data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/mcp"
            client = streamable.StreamableClient(
                url, forwardWmsUserToken=True, timeout=4, sse_read_timeout=5, httpx_client_factory=local_client
            )
            with use_wms_user_token_context("test-user"), request_context(ID):
                reply = run_mcp_async_task(lambda: client.call_tool("test_summary", {"count": 1}))
            assert not reply.startswith("Tool call failed"), reply
            assert json.loads(reply)["content"][0]["text"] == "ok"
            headers, payload = calls.pop()
            assert headers[REQUEST_ID] == ID and headers["Authorization"] == "Bearer test-user"
            assert "X-WMS-Inventory-Request" not in headers and payload["method"] == "tools/call"
            assert ID not in json.dumps(payload) and "test-user" not in json.dumps(payload)
        finally:
            server.shutdown()
            thread.join(timeout=5)

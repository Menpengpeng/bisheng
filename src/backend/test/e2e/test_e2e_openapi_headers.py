"""通过回环 HTTP 服务验证 API 工具的真实请求。不写入租户或工具数据。"""

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from bisheng.tool.domain.services.openapi import OpenApiSchema
from bisheng_langchain.gpts.tools.api_tools.openapi import OpenApiTools
from test.tool.test_openapi_headers import document


@pytest.fixture
def receiver(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get_all("Authorization"), self.headers.get("X-Trace"), body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            thread.join()


async def test_concurrent_api_tool_calls(receiver):
    """AC-01、AC-03 异步工具测试时并发传入两个独立凭据。"""
    url, calls = receiver
    params = OpenApiSchema(document()).parse_paths()[0]
    options = OpenApiSchema.parse_openapi_tool_params("receive", "", params, url, 0)
    api = OpenApiTools.get_api_tool("test", **options)
    await asyncio.gather(
        api.arun({"Authorization": "first", "X-Trace": "trace", "body": "[1]"}),
        api.arun({"Authorization": "Bearer second", "body": "[2]"}),
    )
    assert sorted(calls) == [
        ("/receive", ["Bearer first"], "trace", [1]),
        ("/receive", ["Bearer second"], None, [2]),
    ]


def test_workflow_node(receiver, monkeypatch):
    """AC-01 至 AC-03 通过真实模板、工具执行器和节点事件验证数组与日志。"""
    from bisheng.tool.domain.services import executor
    from bisheng.workflow.nodes.tool.tool import ToolNode

    url, calls = receiver
    params = OpenApiSchema(document()).parse_paths()[0]
    options = OpenApiSchema.parse_openapi_tool_params("receive", "", params, url, 0)
    api = OpenApiTools.get_api_tool("receive", **options)
    info = SimpleNamespace(id=1, name="receive", is_preset=0, api_params=params["parameters"])
    monkeypatch.setattr(executor.GptsToolsDao, "get_tool_by_tool_key", lambda **kw: info)
    monkeypatch.setattr(executor.telemetry_service, "log_event_sync", Mock())
    values = {"Authorization": "Bearer {{#login.token#}}", "page": "3", "body": "[\u00a01,2]"}
    group = SimpleNamespace(params=[SimpleNamespace(key=k, value=v) for k, v in values.items()])
    data = SimpleNamespace(id="tool", type="tool", name="receive", description="", tool_key="receive", group_params=[group])
    state, callback = Mock(), Mock()
    state.get_variable_by_str.return_value = "workflow-credential"
    node = ToolNode(data, "e2e-headers-flow", 1, state, [], 2, callback)
    node._tool = executor.ToolExecutor.init_by_tool_instance(
        api, info, app_id="e2e-headers-flow", app_name="receive", app_type=executor.ApplicationTypeEnum.WORKFLOW, user_id=1
    )
    node.run({})
    assert calls == [("/receive?page=3", ["Bearer workflow-credential"], None, [1, 2])]
    event = callback.on_node_end.call_args.kwargs["data"]
    assert "workflow-credential" not in str(event)
    assert "******" in str(event.log_data)
    echo = {"output": "Bearer workflow-credential"}
    assert "workflow-credential" not in str(node.parse_log("test", echo))
    assert echo["output"] == "Bearer workflow-credential"
    state.get_variable_by_str.return_value = ""
    with pytest.raises(ValueError, match="Missing required header"):
        node.run({})
    assert len(calls) == 1


async def test_tool_test_endpoint(receiver):
    """AC-01、AC-03 编辑器关闭固定鉴权后不再发送旧的查询密钥。"""
    from bisheng.tool.api.tool import tool_run
    from bisheng.tool.domain.schemas import TestToolReq
    from bisheng.tool.domain.services.tool import ToolServices

    url, calls = receiver
    doc = {**document(), "servers": [{"url": url}]}
    parsed = await ToolServices.parse_openapi_schema("", json.dumps(doc))
    child = parsed.children[0]
    assert [p["name"] for p in child.api_params] == ["body", "Authorization", "X-Trace", "page"]
    req = TestToolReq(
        server_host=parsed.server_host,
        extra=child.extra,
        auth_method=0,
        api_location="query",
        parameter_name="old",
        api_key=uuid4().hex,
        request_params={"Authorization": "new", "body": "[3]"},
    )
    response = await tool_run(req=req, login_user=Mock())
    assert response.status_code == 200 and response.status_message == "SUCCESS" and response.data == "ok"
    assert calls == [("/receive", ["Bearer new"], None, [3])]

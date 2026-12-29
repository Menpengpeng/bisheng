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

BUSINESS_ERROR = {
    "error": {
        "code": "Outbound:PalletHasTask",
        "message": "PT-TEST 库存托盘存在其他未完成的任务。请检查",
        "details": None,
        "data": {"0": "PT-TEST"},
        "validationErrors": None,
    }
}


@pytest.fixture
def receiver(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get_all("Authorization"), self.headers.get("X-Trace"), body))
            if self.path.startswith("/conflict"):
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(BUSINESS_ERROR, ensure_ascii=False).encode())
                return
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


@pytest.mark.parametrize("conflict", [False, True])
def test_workflow_node(receiver, monkeypatch, conflict):
    """AC-01 至 AC-03、AC-05 验证工作流输出、数组与日志。"""
    from bisheng.tool.domain.services import executor
    from bisheng.workflow.nodes.tool.tool import ToolNode

    url, calls = receiver
    doc = document()
    path = "/conflict" if conflict else "/receive"
    if conflict:
        doc["paths"][path] = doc["paths"].pop("/receive")
        doc["paths"][path]["post"]["x-return-error-response"] = True
    params = OpenApiSchema(doc).parse_paths()[0]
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
    assert calls == [(f"{path}?page=3", ["Bearer workflow-credential"], None, [1, 2])]
    output = state.set_variable.call_args.args[2]
    if conflict:
        assert json.loads(output) == BUSINESS_ERROR
    else:
        assert output == "ok"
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


@pytest.mark.parametrize("conflict", [False, True])
async def test_tool_test_endpoint(receiver, conflict):
    """AC-01、AC-03、AC-05 验证工具测试的鉴权切换和错误输出。"""
    from bisheng.tool.api.tool import tool_run
    from bisheng.tool.domain.schemas import TestToolReq
    from bisheng.tool.domain.services.tool import ToolServices

    url, calls = receiver
    doc = {**document(), "servers": [{"url": url}]}
    path = "/conflict" if conflict else "/receive"
    doc["paths"][path] = doc["paths"].pop("/receive")
    doc["paths"][path]["post"]["x-return-error-response"] = True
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
    assert response.status_code == 200 and response.status_message == "SUCCESS"
    if conflict:
        assert json.loads(response.data) == BUSINESS_ERROR
    else:
        assert response.data == "ok"
    assert calls == [(path, ["Bearer new"], None, [3])]


async def test_async_fixed_auth_and_default_failure(receiver):
    """AC-05 固定鉴权可开启错误输出。旧动态鉴权工具仍抛出异常。"""
    url, calls = receiver
    params = OpenApiSchema(document()).parse_paths()[0]
    params["path"] = "/conflict"
    with pytest.raises(ValueError, match="api_call_fail: 403"):
        await OpenApiTools(url=url, params=params).arun(Authorization="dynamic", body=[1])
    params["x-return-error-response"] = True
    options = OpenApiSchema.parse_openapi_tool_params("receive", "", params, url, 1, "bearer", "fixed")
    result = await OpenApiTools.get_api_tool("receive", **options).arun({"body": "[2]"})
    assert json.loads(result) == BUSINESS_ERROR
    assert calls == [
        ("/conflict", ["Bearer dynamic"], None, [1]),
        ("/conflict", ["Bearer fixed"], None, [2]),
    ]

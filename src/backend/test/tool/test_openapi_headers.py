"""API 工具的动态请求头、固定鉴权与顶层数组回归测试。"""

import json
from types import SimpleNamespace

import httpx
import pytest

from bisheng.common.errcode.dsh import DshToolUnsupportedError
from bisheng.tool.domain.services.bounded_openapi import BoundedOpenApiTools
from bisheng.tool.domain.services.openapi import OpenApiSchema
from bisheng.tool.domain.services.saved_schema import SavedToolSchema
from bisheng_langchain.gpts.tools.api_tools.openapi import OpenApiTools


def document():
    operation = {
        "operationId": "receive",
        "parameters": [
            {"name": "Authorization", "in": "header", "required": True, "schema": {"type": "string"}},
            {"name": "X-Trace", "in": "header", "schema": {"type": "string"}},
            {"name": "page", "in": "query", "schema": {"type": "integer"}},
        ],
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"type": "array", "items": {"type": "integer"}}}},
        },
    }
    return {"openapi": "3.0.3", "info": {"title": "receive"}, "paths": {"/receive": {"post": operation}}}


def tool(**options):
    params = OpenApiSchema(document()).parse_paths()[0]
    return OpenApiTools(url="https://fixture.example", params=params, **options)


@pytest.mark.parametrize("value", [None, "", " ", "Bearer ", "Bearer Bearer bad", "bad\r\nX-Test: injected", {}])
def test_invalid_authorization_fails_before_request(value):
    """AC-03 缺失、歧义或非法凭据不得发送或出现在异常中。"""
    with pytest.raises(ValueError, match=r"header|Bearer") as caught:
        tool().run(Authorization=value, body=[1])
    assert "bad" not in str(caught.value)


@pytest.mark.parametrize("flag", [False, "true", 1])
def test_error_output_requires_explicit_boolean(monkeypatch, flag):
    """AC-05 只有布尔值 true 能开启错误输出。"""
    doc = document()
    doc["paths"]["/receive"]["post"]["x-return-error-response"] = flag
    params = OpenApiSchema(doc).parse_paths()[0]
    monkeypatch.setattr("requests.post", lambda *a, **kw: SimpleNamespace(status_code=403, text="private"))
    with pytest.raises(ValueError, match="api_call_fail: 403"):
        OpenApiTools(url="https://fixture.example", params=params).run(Authorization="fixture", body=[1])


@pytest.mark.parametrize("status", [400, 403, 409, 422])
def test_safe_business_error(monkeypatch, status):
    """AC-05 保留业务错误并清除固定密钥、动态凭据及调试详情。"""
    impl = tool(headers={"X-Key": "fixed-value"})
    impl.params["x-return-error-response"] = True
    body = {
        "error": {
            "code": "Outbound:PalletHasTask",
            "message": "托盘已占用 fixed-value Bearer dynamic-value",
            "data": {"0": "PT-TEST", "1": "dynamic-value", "headers": "private"},
            "details": "private",
            "validationErrors": [{"stack": "private"}],
        }
    }
    response = SimpleNamespace(status_code=status, content=json.dumps(body).encode())
    monkeypatch.setattr("requests.post", lambda *a, **kw: response)
    result = impl.run(Authorization="dynamic-value", body=[1])
    error = json.loads(result)["error"]
    assert error["code"] == "Outbound:PalletHasTask" and error["message"].startswith("托盘已占用")
    assert error["data"]["0"] == "PT-TEST"
    assert all(value not in result for value in ("fixed-value", "dynamic-value", "private"))


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_safe_fallback_without_dynamic_headers(monkeypatch, status):
    """AC-05 即使没有动态请求头也不透传鉴权错误、服务器诊断信息或 HTML。"""
    impl = OpenApiTools(url="https://fixture.example", params={
        "path": "/test", "method": "get", "parameters": [], "x-return-error-response": True
    })
    body = b"<html>private</html>" if status == 403 else b'{"error":{"message":"private"}}'
    monkeypatch.setattr("requests.get", lambda *a, **kw: SimpleNamespace(status_code=status, content=body))
    result = impl.run()
    assert json.loads(result)["error"]["code"] == f"HTTP_{status}"
    assert "private" not in result


def test_transport_timeout_still_raises(monkeypatch):
    """AC-05 无 HTTP 响应时继续抛出网络异常。"""
    def timeout(*args, **kwargs):
        raise TimeoutError("timeout")

    monkeypatch.setattr("requests.post", timeout)
    impl = tool()
    impl.params["x-return-error-response"] = True
    with pytest.raises(TimeoutError):
        impl.run(Authorization="fixture", body=[1])


@pytest.mark.parametrize("name", ["Host", "Cookie", "Content-Length", "X-Forwarded-For", "body", "AUTHORIZATION"])
def test_reject_unsafe_or_ambiguous_header(name):
    """AC-03 拒绝连接控制头和同名参数。"""
    doc = document()
    doc["paths"]["/receive"]["post"]["parameters"][1]["name"] = name
    with pytest.raises(ValueError, match="header"):
        OpenApiSchema(doc).parse_paths()


def test_fixed_auth_and_legacy_array(monkeypatch):
    """AC-02 固定鉴权不可覆盖。旧版顶层数组仍保持原样。"""
    sent = []
    monkeypatch.setattr(
        "requests.post", lambda url, **kwargs: sent.append(kwargs) or SimpleNamespace(status_code=200, text="ok")
    )
    impl = tool(headers={"authorization": "fixed"})
    impl.run(body="[1, 2]", Authorization="ignored")
    impl.params["parameters"] = impl.params["parameters"][:1]
    impl.run(body="[1, 2]")
    for request in sent:
        assert request["headers"] == {"authorization": "fixed"}
        assert request["json"] == [1, 2]
        assert request["params"] == {}
    with pytest.raises(ValueError, match="JSON array"):
        impl.run(body="{}")


def test_object_body_with_path_and_query(monkeypatch):
    """AC-02 路径、查询、请求头和对象正文互不混入。"""
    doc = document()
    op = doc["paths"].pop("/receive")["post"]
    op["parameters"].append({"name": "id", "in": "path", "schema": {"type": "string"}})
    op["requestBody"]["content"]["application/json"]["schema"] = {
        "type": "object", "properties": {"amount": {"type": "integer"}}
    }
    doc["paths"]["/receive/{id}"] = {"post": op}
    params = OpenApiSchema(doc).parse_paths()[0]

    def post(url, **kwargs):
        assert url == "https://fixture.example/receive/a"
        assert kwargs["headers"] == {"Authorization": "Bearer abc"}
        assert kwargs["json"] == {"amount": 4} and kwargs["params"] == {"page": 2}
        return SimpleNamespace(status_code=401, text="echo abc")

    monkeypatch.setattr("requests.post", post)
    with pytest.raises(ValueError, match="401") as caught:
        OpenApiTools(url="https://fixture.example", params=params).run(id="a", page="2", amount="4", Authorization="abc")
    assert "abc" not in str(caught.value)


@pytest.mark.parametrize("auth_type", ["basic", "bearer", "custom"])
def test_saved_auth_with_dynamic_trace(auth_type, monkeypatch):
    """AC-02、AC-03 固定授权与动态业务头并存且不会被同名输入替换。"""
    params = OpenApiSchema(document()).parse_paths()[0]
    params.update(api_location="header", parameter_name="Authorization")
    options = OpenApiSchema.parse_openapi_tool_params("receive", "", params, "https://fixture.example", 1, auth_type, "key")
    sent = []
    monkeypatch.setattr(
        "requests.post", lambda url, **kw: sent.append(kw) or SimpleNamespace(status_code=200, text="ok")
    )
    impl = OpenApiTools.get_api_tool("receive", **options)
    impl.invoke({"body": "[3]", "authorization": "replacement", "X-Trace": "test"})
    expected = {"basic": "Basic key", "bearer": "Bearer key", "custom": "key"}
    assert sent[0]["headers"] == {
        "Content-Type": "application/json", "Authorization": expected[auth_type], "X-Trace": "test"
    }
    assert sent[0]["params"] == {} and sent[0]["json"] == [3]


async def test_bounded_array(monkeypatch):
    """AC-04 受限调用按保存定义校验并保留整数精度。"""
    doc = document()
    params = OpenApiSchema(doc).parse_paths()[0]
    category = SimpleNamespace(server_host="https://fixture.example", openapi_schema=json.dumps(doc), extra="{}")
    saved = SimpleNamespace(name="receive", extra=json.dumps(params))
    schema = SavedToolSchema.from_saved(saved, category)
    args = schema.validate({"body": [9007199254740993], "page": 2, "Authorization": "abc"})
    calls = []
    original = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(200, text="ok"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=transport, **kw))
    impl = BoundedOpenApiTools(url=category.server_host, params=params, max_output_bytes=100)
    assert await impl.arun(**args) == "ok"
    assert calls[0].headers["authorization"] == "Bearer abc"
    assert calls[0].url.query == b"page=2"
    assert calls[0].content == b"[9007199254740993]"
    category.extra = json.dumps({"api_location": "header", "parameter_name": "AUTHORIZATION"})
    with pytest.raises(DshToolUnsupportedError):
        SavedToolSchema.from_saved(saved, category)

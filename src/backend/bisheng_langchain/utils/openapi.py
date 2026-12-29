import json
import re
from typing import Any

# 工作流节点的富文本编辑器会把行首缩进写成 U+00A0(NBSP) 等 Unicode 空格，
# 而 Python 的 json 只接受 空格/\t/\n/\r 作为空白，会直接抛 JSONDecodeError。
# 解析前先归一化这类字符，避免用户填写的 JSON 被当成普通字符串透传。
_UNICODE_SPACES = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff]")

_BLOCKED_HEADERS = {
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "content-type",
    "content-encoding",
    "accept-encoding",
    "cookie",
    "set-cookie",
    "te",
    "trailer",
    "upgrade",
    "expect",
    "keep-alive",
    "forwarded",
    "x-real-ip",
    "x-http-method-override",
    "x-original-url",
    "x-rewrite-url",
}


def header_parameters(parameters: list[dict]) -> dict[str, dict]:
    """仅允许声明的简单请求头。避免同名参数在扁平的工具输入中互相覆盖。"""
    headers = {}
    other_names = {p["name"].lower() for p in parameters if p.get("in") != "header" and "name" in p}
    for param in parameters:
        if param.get("in") != "header":
            continue
        name = param["name"]
        key = name.lower()
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
            or key in _BLOCKED_HEADERS
            or key.startswith(("proxy-", "x-forwarded-"))
            or key in {"proxy", "self", "config", "callbacks", "run_manager", "tool_call_id", "output"}
            or param.get("style", "simple") != "simple"
            or "content" in param
            or param["schema"]["type"] not in {"string", "integer", "number", "boolean"}
            or (key == "authorization" and param["schema"]["type"] != "string")
        ):
            raise ValueError("Unsupported OpenAPI header")
        if key in other_names or key in headers:
            raise ValueError(f"Ambiguous OpenAPI header: {name}")
        headers[key] = param
    return headers


def header_value(name: str, value: Any) -> str:
    """Authorization 兼容裸 token 和已带 Bearer 前缀的变量。"""
    if type(value) not in (str, float, int, bool):
        raise ValueError(f"Invalid header: {name} (type {type(value).__name__})")
    text = str(value).lower() if isinstance(value, bool) else str(value)
    # 富文本编辑器和外部粘贴可能带入首尾空白或不间断空格，归一化后再校验。
    text = _UNICODE_SPACES.sub(" ", text).strip()
    if not re.fullmatch(r"[ -~]+", text):
        # 只给出非法字符的编码位，不回显请求头的值。
        invalid = sorted({f"U+{ord(ch):04X}" for ch in text if not re.fullmatch(r"[ -~]", ch)})
        raise ValueError(f"Invalid header: {name} ({', '.join(invalid) or 'empty'})")
    if name.lower() == "authorization":
        if not isinstance(value, str):
            raise ValueError("Invalid Bearer token")
        token = re.sub(r"^Bearer +", "", text, flags=re.IGNORECASE)
        if " " in token or token.lower() in {"bearer", "none", "null"}:
            raise ValueError("Invalid Bearer token")
        return f"Bearer {token}"
    return text


def convert_data_type_no_error(v: Any, data_type: Any) -> Any:
    try:
        return data_type(v)
    except Exception as e:
        return v


def loads_json_no_error(v: Any) -> Any:
    """解析JSON字符串，兼容富文本编辑器写入的 Unicode 空白字符。"""
    try:
        return json.loads(v)
    except json.JSONDecodeError:
        return json.loads(_UNICODE_SPACES.sub(" ", v))


def convert_openapi_field_value(v: Any, field_type: str) -> Any:
    """Convert field value based on OpenAPI schema type."""
    v_type = type(v)
    if field_type == "number" and v_type != float:
        return convert_data_type_no_error(v, float)
    elif field_type == "integer" and v_type != int:
        return convert_data_type_no_error(v, int)
    elif field_type == "boolean" and v_type != bool:
        return str(v).strip().lower() == "true"
    elif field_type == "string" and v_type != str:
        return convert_data_type_no_error(v, str)
    elif field_type == "array" and v_type != list:
        return convert_data_type_no_error(v, loads_json_no_error)
    elif field_type in ["object", "dict"] and v_type != dict:
        return convert_data_type_no_error(v, loads_json_no_error)
    return v

import json
from typing import Dict

from bisheng.tool.domain.const import AuthMethod, AuthType
from bisheng_langchain.utils.openapi import header_parameters


class OpenApiSchema:
    def __init__(self, contents: dict):
        self.parameter_name = None
        self.api_location = None
        self.contents = contents
        self.version = contents["openapi"]
        self.info = contents["info"]
        self.title = self.info["title"]
        self.auth_type = "basic"
        self.auth_method = 0
        self.description = self.info.get("description", "")
        self.default_server = ""
        self.apis = []

    def parse_server(self) -> str:
        """
        get the default server url
        """
        if self.contents.get("servers") is None:
            raise Exception("openapi schema must have servers")
        servers = self.contents["servers"]
        if isinstance(servers, list):
            self.default_server = servers[0]["url"]
        else:
            self.default_server = servers["url"]

        security_schemes = self.contents.get("components", {}).get("securitySchemes", {})
        api_key_auth = security_schemes.get("ApiKeyAuth", {})

        # Get certification type
        auth_type = api_key_auth.get("type")
        if auth_type == "apiKey":
            self.auth_type = "custom"
        elif auth_type == "http":
            self.auth_type = api_key_auth.get("schema")
        else:
            self.auth_type = "basic"

        # Set authentication method
        self.auth_method = 1 if auth_type in ("apiKey", "http") else 0

        # Dapatkan API Location and parameter name
        self.api_location = api_key_auth.get("in")
        self.parameter_name = api_key_auth.get("name")
        return self.default_server

    def parse_paths(self) -> list[dict]:
        paths = self.contents["paths"]

        self.apis = []

        for path, path_info in paths.items():
            for method, method_info in path_info.items():
                if method not in ["get", "post", "put", "delete"]:
                    continue
                one_api_info = {
                    "path": path,
                    "method": method,
                    "description": method_info.get("description", "") or method_info.get("summary", ""),
                    "operationId": method_info["operationId"],
                    "parameters": [],
                }
                if method_info.get("x-return-error-response") is True:
                    one_api_info["x-return-error-response"] = True
                if "requestBody" in method_info:
                    for content_type, content in method_info["requestBody"]["content"].items():
                        if "$ref" in content["schema"]:
                            schema_ref = content["schema"]["$ref"]
                            schema_name = schema_ref.split("/")[-1]
                            schema = self.contents["components"]["schemas"][schema_name]
                        else:
                            schema = content["schema"]

                        # 二开: 支持 OpenAPI requestBody 直接为数组的场景
                        if schema.get("type") == "array":
                            items = schema.get("items", {})
                            if "$ref" in items:
                                item_name = items["$ref"].split("/")[-1]
                                items = self.contents["components"]["schemas"][item_name]
                            one_api_info["body_parameter_name"] = "body"
                            one_api_info["content_type"] = content_type
                            one_api_info["parameters"].append(
                                {
                                    "name": "body",
                                    "description": schema.get("description", "JSON request body"),
                                    "in": "body",
                                    "required": method_info["requestBody"].get("required", False),
                                    "schema": {"type": "array", "items": items},
                                }
                            )
                        elif "properties" in schema:
                            for param_name, param_info in schema["properties"].items():
                                param = {
                                    "name": param_name,
                                    "description": param_info.get("description", ""),
                                    "in": "body",
                                    "required": param_name in schema.get("required", []),
                                    "schema": {
                                        "type": param_info.get("type", "string"),
                                        "title": param_info.get("title", param_name),
                                        "properties": param_info.get("properties", {}),
                                        "items": param_info.get("items", {}),
                                    },
                                }
                                one_api_info["parameters"].append(param)
                # 请求头、路径和查询参数可以与请求体同时存在。保留原有 body 顺序。
                for param in method_info.get("parameters", []):
                    if "requestBody" in method_info and param.get("in") not in {"header", "path", "query"}:
                        continue
                    one_api_info["parameters"].append({"description": "", **param})
                header_parameters(one_api_info["parameters"])
                self.apis.append(one_api_info)
        return self.apis

    @staticmethod
    def parse_openapi_tool_params(
        name: str,
        description: str,
        extra: str | Dict,
        server_host: str,
        auth_method: int,
        auth_type: str = None,
        api_key: str = None,
    ):
        if isinstance(extra, str):
            extra = json.loads(extra)
        if auth_method == AuthMethod.NO.value and any(p.get("in") == "header" for p in extra.get("parameters", [])):
            # 切换到动态鉴权后忽略编辑器残留的固定密钥和查询参数配置。
            extra = {**extra, "api_location": None}
            api_key = None
        # Stitching request header
        headers = {}
        if auth_method == AuthMethod.API_KEY.value:
            if auth_type == AuthType.CUSTOM.value:
                location = extra["api_location"]
                parameter_name = extra["parameter_name"]
                if location == "header":
                    headers = {parameter_name: api_key}
            elif auth_type == AuthType.BASIC.value:
                headers = {"Authorization": f"Basic {api_key}"}
            elif auth_type == AuthType.BEARER.value:
                headers = {"Authorization": f"Bearer {api_key}"}

        if extra.get('content_type'):
            headers['Content-Type'] = extra['content_type']

        # Back to initialization openapiRequired input parameters
        params = {
            "params": extra,
            "headers": headers,
            "api_key": api_key,
            "url": server_host,
            "description": name + description if description else name,
        }
        return params

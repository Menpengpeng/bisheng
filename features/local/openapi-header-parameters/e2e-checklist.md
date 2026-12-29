# 工作流工具节点验收

仅在测试环境使用虚构凭据和回显服务。

- [ ] AC-01 在 API 工具的 `post.parameters` 增加 `{"name":"Authorization","in":"header","required":true,"schema":{"type":"string"}}`。鉴权选择“无”。确认工具测试和新拖入的节点都出现 `Authorization` 与 `body`。
- [ ] AC-02 将上游 token 变量绑定到 `Authorization`，输入 `[{"id":1}]`。确认服务收到单个 Bearer 头和顶层数组，URL 与正文不包含凭据。
- [ ] AC-03 改用带 Bearer 前缀的变量再次运行。确认前缀不重复，节点输入日志中凭据被遮蔽，空 token 不发请求。
- [ ] AC-03 运行原来使用固定鉴权的数组工具，确认不需修改已有节点。
- [ ] AC-04 使用受限调用测试同一工具，确认未声明字段及覆盖固定鉴权的请求被拒绝。

# pdf2zh-mcp

给 [pdf2zh-next](https://github.com/PDFMathTranslate/PDFMathTranslate-next) 写的远程 MCP 服务。

- 原版镜像不改，MCP 作为独立服务，用子进程调用 `pdf2zh` 命令行。
- Bearer token 认证；agent 不传任何 API Key，密钥只在服务器配置里。
- 工具：`list_services`、`submit_translation`、`get_task`（异步，避免客户端超时）。

状态：**仅有设计，尚未实现。** 详细背景、已验证的事实、待决问题和验收标准见 [HANDOFF.md](HANDOFF.md)。
部署示例见 `docker-compose.example.yml` 和 `config.example.toml`。

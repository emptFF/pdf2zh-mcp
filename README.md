# pdf2zh-mcp

给 [pdf2zh-next](https://github.com/PDFMathTranslate/PDFMathTranslate-next) 写的远程 MCP 服务。

- **原版镜像不改**：MCP 作为独立 compose 服务运行在同一镜像内，通过子进程（参数列表，无 shell 拼接）调用 `pdf2zh` CLI。
- **依赖隔离**：使用 `uv` 将独立的 Python 3.12 与虚拟环境安装到 `/opt/mcp`，升级上游镜像不影响 MCP。
- **Bearer Token 认证**：所有 `/mcp` 与 `/upload` 请求均需 `Authorization: Bearer <MCP_BEARER_TOKEN>`；agent 不传任何翻译 API Key，密钥只保留在服务端配置中。
- **异步任务与重启持久化**：任务元数据持久化在输出目录的 `<task_id>/task.json`，限制并发数（默认 1），重启后已完成任务与随机令牌下载链接仍可用。
- **安全防护**：`file_url` 仅允许 `http/https`，默认允许内网 IP（可通过 `MCP_ALLOW_PRIVATE_IPS=false` 开启严格公网 IP 校验），限制文件大小并校验 `%PDF-` 文件头。

详细设计背景与验收标准见 [HANDOFF.md](HANDOFF.md)。

## MCP 工具

| 工具 | 参数 | 说明 |
|---|---|---|
| `list_services` | 无 | 返回当前可用翻译服务（默认配置与已配置服务排在最前，标出 `default_service` 和 `is_default`）以及文件上传说明，不暴露任何密钥 |
| `create_upload_url` | 无 | 生成一次性、15 分钟过期的预签名上传链接（`POST /uploads/<token>`，无需 Bearer Token，适合经 Magpie 等 MCP 网关接入的场景） |
| `submit_translation` | `service` (可选，默认使用服务端默认配置), `lang_out` (默认 `zh-CN`), `lang_in` (默认 `auto`), `file_url` / `upload_id` / `file_base64`（三选一）, `pages` (可选), `model` (可选) | 立即返回 `task_id`，后台排队执行翻译；传入 `model` 可临时覆盖该供应商的默认模型 |
| `get_task` | `task_id` | 返回任务状态（`queued`/`downloading`/`running`/`completed`/`failed`/`cancelled`）、进度、最新日志行、错误信息以及 `mono`/`dual` PDF 下载链接 |
| `cancel_task` | `task_id` | 取消排队中或运行中的任务并立即释放并发槽位 |

## HTTP 端点

- `POST /mcp`：MCP Streamable HTTP 端点（需 Bearer Token）
- `POST /uploads/{upload_token}`：一次性预签名 PDF 上传端点（由 `create_upload_url` 生成，无需 Bearer Token）
- `POST /upload`：直连上传本地 PDF（`multipart/form-data` 字段 `file` 或原始 `application/pdf` body，需 Bearer Token），返回 `upload_id`
- `GET /downloads/{download_token}/{filename}`：通过 256-bit 随机令牌下载译文 PDF，不依赖网页登录
- `GET /health`：健康检查（返回 `{"status": "ok"}`）

## 环境变量

| 变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `MCP_BEARER_TOKEN` | 是 | - | Bearer 认证令牌，放在 `.env` 中，勿提交到仓库 |
| `PDF2ZH_CONFIG_FILE` | 否 | - | `pdf2zh` TOML 配置文件路径（如 `/config/config.toml`） |
| `MCP_OUTPUT_DIR` | 否 | `/app/pdf2zh_files` | 翻译输出与任务持久化目录 |
| `MCP_PUBLIC_BASE_URL` | 否 | 空（相对路径） | 外部可访问的基地址（如 `https://mcp.example.com`），用于拼接下载链接 |
| `MCP_MAX_CONCURRENT` | 否 | `1` | 最大并发翻译任务数（建议 1～2） |
| `MCP_MAX_FILE_SIZE_MB` | 否 | `50` | 允许下载或上传的最大 PDF 大小（MB） |
| `MCP_TASK_TIMEOUT_SECONDS` | 否 | `1800` | 单任务最长执行时间（秒） |
| `MCP_ALLOWED_SERVICES` | 否 | 全部已配置+免费服务 | 可选白名单，逗号分隔（如 `DeepSeek,OpenAICompatible,SiliconFlowFree`） |
| `MCP_ALLOWED_HOSTS` | 否 | 关闭 Host 校验 | 可选 DNS Rebinding Host 白名单（逗号分隔） |
| `MCP_ALLOW_PRIVATE_IPS` | 否 | `true` | 是否允许 `file_url` 访问内网/私有 IP（设为 `false` 仅允许公网 IP） |
| `PDF2ZH_BIN` | 否 | `pdf2zh` | `pdf2zh` 可执行文件路径 |

## 部署步骤

1. 将本仓库放到宿主机挂载目录（如 `/docker-app/pdf-to-zh/mcp`）。
2. 使用上游镜像自带的 `uv` 初始化隔离的 Python 3.12 环境：
   ```bash
   docker run --rm \
     -v /docker-app/pdf-to-zh/mcp:/opt/mcp \
     awwaawwa/pdfmathtranslate-next \
     /bin/sh /opt/mcp/scripts/setup_env.sh
   ```
3. 参考 `docker-compose.example.yml` 和 `config.example.toml` 配置 compose 与 `.env`（设置 `MCP_BEARER_TOKEN`、`MCP_PUBLIC_BASE_URL`），然后启动：
   ```bash
   docker compose up -d
   ```
4. 反向代理（Nginx）示例：
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:37861;
       proxy_http_version 1.1;
       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_buffering off;
       proxy_read_timeout 300s;
   }
   ```

## 本地开发与测试

```bash
uv sync --python 3.12
uv run pytest -v
```

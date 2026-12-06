# 交接文档：pdf2zh-next 远程 MCP 服务

> 写给接手的 agent 或开发者。目标是新建一个独立的 MCP 服务，替换掉靠 `gradio[mcp]` 自动生成的 MCP。
> 标注"已验证"的内容是读源码或实际请求得到的，标注"未验证"的需要你动手确认。

## 1. 背景与目标

用户在服务器上用 Docker 跑 `awwaawwa/pdfmathtranslate-next`（pdf2zh-next 2.10.2，Gradio < 5.36）。
他自己构建了一个改造镜像 `pdf2zh-next:mcp`：装了 `gradio[mcp]==5.35.0` 并设置 `GRADIO_MCP_SERVER=True`，
让网页界面自动变成 MCP 服务。测试站点是 `translate.cloud.huxiaofan.com`。

目标：**保持原版镜像不变**，另写一个干净的 MCP 服务，让远程 agent 能翻译 PDF。

## 2. 现有方案的问题（已验证）

1. **MCP 没有认证。** 网页登录（`auth_file`）只保护网页和普通 API。
   对站点实测：`/gradio_api/info` 和 `/config` 返回 401，`/gradio_api/mcp/schema` 返回 200 并列出全部工具。
   原因是 Gradio 把 MCP 挂成独立子应用，绕过了登录检查。上游修复在 gradio PR #14053，
   但 pdf2zh-next 的 `pyproject.toml` 限定 `gradio<5.36`，不能升级。
2. **匿名调用者能做的事**：用掉翻译额度（`translate_files`）、改写配置（`save_config`）、
   在 `disable_gui_sensitive_input=false` 时读出 API Key（`load_saved_config_to_ui`）、让服务器下载任意 URL（Link 模式）。
3. **没法指定 provider。** `translate_files(file_type, file_input, link_input, *ui_args)` 用了可变参数，
   Gradio 把参数编号成 `param_3`…`param_194`，没有说明。`param_3` 是翻译服务，`param_4` 源语言，`param_5` 目标语言，
   `param_6` 页面范围，`param_7` 自定义页码。API Key 也是这些编号参数之一。
4. 共暴露 26 个工具，大多是界面操作；文件输入只接受 http 链接；翻译是同步长耗时调用，容易超时。

## 3. 已选定的方案

不用 Gradio MCP。自己写一个 Python MCP 服务，**用子进程调用镜像自带的命令行**，不 import pdf2zh 的代码。

- 用户已确认容器里有 `/usr/local/bin/pdf2zh` 和 `/usr/local/bin/pdf2zh_next`（已验证）。
- 原版 Dockerfile：基础镜像 `ghcr.io/astral-sh/uv:python3.13-bookworm-slim`，`WORKDIR /app`，`CMD ["pdf2zh", "--gui"]`（已验证）。
- **部署形态：同一个原版镜像起两个 compose 服务**（推荐）。一个跑网页，一个跑 MCP，MCP 服务只覆盖 `command`。
  备选是单容器加启动脚本（见 `docker-compose.example.yml` 的注释），稳定性靠脚本里的重启循环，不如两个服务。
- **依赖隔离**：用镜像自带的 uv 把独立的 Python 3.12 和 `mcp`、`uvicorn` 装进挂载目录 `/opt/mcp`
  （设置 `UV_PYTHON_INSTALL_DIR=/opt/mcp/python`），这样镜像升级换 Python 版本也不会让 MCP 环境失效。
- agent 在服务器外面，所以 agent 到服务器必须走网络。MCP 使用 **Streamable HTTP** 传输，
  不是 STDIO（容器之间没有父子进程关系，STDIO 不适用；挂载 `docker.sock` 等于给宿主机 root，不要做）。

## 4. 要实现的功能

**工具（参数名要清晰，写好描述）：**

| 工具 | 参数 | 说明 |
|---|---|---|
| `list_services` | 无 | 返回可用的翻译服务（对应配置里已有 `[xxx_detail]` 的服务，加 Google/Bing/SiliconFlowFree 这类无需密钥的） |
| `submit_translation` | `file_url`（或上传方式，见 6）, `service`, `lang_in`, `lang_out`, `pages`（可选）| 立即返回 `task_id`，后台执行 |
| `get_task` | `task_id` | 返回状态（排队/运行中/完成/失败）和进度、错误信息、下载链接 |

**非功能要求：**

- **认证**：Bearer token，从环境变量读取。未带或错误返回 401。token 不写进代码和仓库。
- **密钥**：**agent 不传密钥。** 服务名对应配置文件里的段，密钥只从配置文件或环境变量读。
- **并发限制**：同时最多 1～2 个翻译任务，其余排队。每次翻译会启动新进程并加载版面分析模型，吃内存。
- **任务持久化**：任务状态至少放在输出目录的 JSON 文件里，MCP 重启后还能查。
- **下载**：结果写到共享输出目录，返回带随机令牌的下载链接，由反向代理或服务本身提供，不依赖网页登录。
- **输入校验**：`file_url` 只允许 http/https，限制文件大小，禁止指向内网地址（防 SSRF）；`service` 必须在白名单里；
  `pages` 只允许数字、逗号和连字符；所有参数以列表形式传给子进程，不要拼 shell 字符串。
- **日志**：加 `[mcp]` 前缀，不要记录密钥和完整配置。

## 5. 命令行调用（部分已验证）

- 命令行参数由配置字段自动生成：字段名把 `_` 换成 `-`（`config/main.py` 约第 96 行，已验证）。
  例如 `lang_out` 对应 `--lang-out`，`pages` 对应 `--pages`，`output` 对应 `--output`，`config_file` 对应 `--config-file`。
- 选服务用开关，名字是服务名小写，如 `--deepseek`、`--openaicompatible`（来自 `cli_flag_name`，已验证）。
- 示例（**未验证**，需先在容器里 `pdf2zh --help` 确认）：
  `pdf2zh --deepseek --lang-out zh-CN --pages 1-5 --output /app/pdf2zh_files/<task_id> /app/pdf2zh_files/<task_id>/input.pdf`
- 需确认：输出文件命名（`*-mono.pdf`、`*-dual.pdf`）、进度如何从输出解析、`--lang-in` 和语言代码的写法（`zh-CN`、`en`）。

## 6. 待决定的问题

1. **文件怎么交给服务**：只支持 URL 最简单。agent 有本地文件时需要上传，可以加一个带同样 token 的 HTTP 上传接口，
   或者 agent 先把文件放到对象存储再给链接。
2. **下载链接由谁提供**：MCP 进程自己用 Starlette 的静态路由，还是反向代理直接提供输出目录。
3. 是否需要和用户的 n8n 联动（n8n 的 MCP Server Trigger 支持 Bearer 认证）。
   用户倾向先不依赖 n8n；如果用，让 n8n 调这个服务的简单接口，**不要**让 n8n 去调 Gradio（要模拟登录并传约 190 个参数，很脆弱）。

## 7. 配置文件知识（已验证，来自 `config/main.py` 和 `translate_engine_model.py`）

- 默认配置路径：`~/.config/pdf2zh/config.v3.toml`。`PDF2ZH_CONFIG_FILE` 指定的文件优先级更高，环境变量 `PDF2ZH_字段名大写` 更高。
- 选默认服务：在文件**最顶部**写 `服务名小写 = true`（TOML 要求顶层键在所有 `[段]` 之前），每个服务的参数写在 `[服务名小写_detail]` 段。
- 常用字段：
  - OpenAI：`openai_model`、`openai_base_url`、`openai_api_key`
  - OpenAICompatible：`openai_compatible_model`、`openai_compatible_base_url`、`openai_compatible_api_key`
  - DeepSeek：`deepseek_model`、`deepseek_api_key`
  - AliyunDashScope：`aliyun_dashscope_model`、`aliyun_dashscope_base_url`、`aliyun_dashscope_api_key`
  - SiliconFlow、Gemini、Zhipu、DeepL（`deepl_auth_key`）、QwenMt 同理
- 配置文件有任何错误时，整个文件会被跳过，日志里出现 `Error in test_config`，程序不会退出。
- 程序保存配置时先写临时文件再改名（`config/main.py` 第 626～627 行），所以要挂载**整个目录**，不能只挂单个文件。
- `[gui_settings]` 里建议 `disable_gui_sensitive_input = true`、`disable_config_auto_save = true`。
  `enabled_services` 用逗号分隔，不要加空格。

## 8. 部署要点

- 网页服务和 MCP 服务共用：`/docker-app/pdf-to-zh/userconfig` 挂到 `/root/.config/pdf2zh`（**不要**加 `:ro`，升级后程序要写新版本默认配置）、
  `/docker-app/pdf-to-zh/output` 挂到 `/app/pdf2zh_files`。容器内 home 目录需用 `echo $HOME` 确认是否为 `/root`（未验证）。
- 首次运行会下载模型和字体，MCP 容器也要设置 `HF_ENDPOINT=https://hf-mirror.com`，缓存目录最好和网页服务共用。
- 反向代理给 MCP 路径做 SSE/流式支持：`proxy_buffering off`，`proxy_read_timeout` 调大。
- **安全收尾**：新服务上线后，把现有镜像里的 `GRADIO_MCP_SERVER` 去掉，换回原版镜像，关掉公网上的 `/gradio_api/mcp/`。
  这之前，该站点的 MCP 是对公网开放的。

## 9. 验收标准

1. 不带 token 请求 MCP 返回 401；带正确 token 能列出工具。
2. `list_services` 只返回配置里可用的服务。
3. `submit_translation` 对一个小 PDF（2～3 页）用某个已配置服务翻译成功，`get_task` 最终给出可下载的 mono 和 dual PDF。
4. 换另一个服务（不改任何密钥参数）也能成功。
5. 重启 MCP 容器后，已完成任务的状态和下载链接仍可用。
6. 网页界面不受影响，仍需登录。
7. 升级原版镜像标签后，MCP 仍能启动（依赖隔离有效）。

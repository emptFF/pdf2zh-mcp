"""End-to-end tests for pdf2zh-mcp: auth, MCP Streamable HTTP, upload, download, and restart persistence."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import stat
import sys
from pathlib import Path

import httpx

from pdf2zh_mcp.app import create_app
from pdf2zh_mcp.settings import ServerSettings

FAKE_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def _create_fake_pdf2zh(script_path: Path) -> Path:
    script = f"""#!{sys.executable}
import os
import sys
from pathlib import Path

# Verify MCP secrets and GUI flags were stripped from subprocess env
assert "MCP_BEARER_TOKEN" not in os.environ, "MCP_BEARER_TOKEN leaked to subprocess"
assert "PDF2ZH_GUI" not in os.environ, "PDF2ZH_GUI leaked to subprocess"

args = sys.argv[1:]
out_dir = Path(args[args.index("--output") + 1])
service_flags = [a for a in args if a in ("--deepseek", "--openaicompatible", "--google")]
assert len(service_flags) == 1, f"Expected 1 service flag, got {{args}}"
input_pdf = Path(args[-1])
assert input_pdf.is_file(), f"Missing input PDF: {{input_pdf}}"

model_override = ""
if "--openai-compatible-model" in args:
    model_override = args[args.index("--openai-compatible-model") + 1]

print("Translating 30%", flush=True)
print("Typesetting 80%", flush=True)

marker = f"%PDF-1.4\\n% translated by {{service_flags[0]}} model={{model_override}}\\n%%EOF\\n".encode()
(out_dir / "input-mono.pdf").write_bytes(marker)
(out_dir / "input-dual.pdf").write_bytes(marker)
"""
    script_path.write_text(script, encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IEXEC)
    return script_path


@contextlib.asynccontextmanager
async def _asgi_client(settings: ServerSettings):
    asgi_app = create_app(settings)
    starlette_app = asgi_app.app
    async with starlette_app.router.lifespan_context(starlette_app):
        transport = httpx.ASGITransport(app=asgi_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            timeout=15.0,
        ) as client:
            yield client


async def _mcp_rpc(
    client: httpx.AsyncClient,
    token: str | None,
    method: str,
    params: dict | None = None,
    req_id: int = 1,
) -> httpx.Response:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
    return await client.post("/mcp", json=payload, headers=headers)


def _extract_jsonrpc(resp: httpx.Response) -> dict:
    ct = resp.headers.get("content-type", "")
    if "text/event-stream" in ct:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                data = line[len("data:") :].strip()
                if data:
                    return json.loads(data)
        raise AssertionError(f"No SSE data payload found in: {resp.text!r}")
    return resp.json()


def _extract_tool_json(rpc_body: dict) -> dict:
    assert "result" in rpc_body, f"Unexpected RPC response: {rpc_body}"
    result = rpc_body["result"]
    assert not result.get("isError"), f"Tool returned error: {result}"
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        return result["structuredContent"]
    text = result["content"][0]["text"]
    return json.loads(text)


async def test_full_mcp_lifecycle_and_restart_persistence(tmp_path: Path):
    fake_bin = _create_fake_pdf2zh(tmp_path / "fake_pdf2zh.py")
    config_toml = tmp_path / "config.toml"
    config_toml.write_text(
        """
deepseek = true

[deepseek_detail]
deepseek_model = "deepseek-chat"
deepseek_api_key = "sk-test-deepseek-secret"

[openaicompatible_detail]
openai_compatible_model = "qwen-plus"
openai_compatible_base_url = "https://example.com/v1"
openai_compatible_api_key = "sk-test-compat-secret"
""",
        encoding="utf-8",
    )
    output_dir = tmp_path / "output"
    token = "super-secret-mcp-token"

    settings = ServerSettings(
        bearer_token=token,
        host="127.0.0.1",
        port=8000,
        output_dir=output_dir,
        config_file=config_toml,
        default_user_config_file=tmp_path / "missing_user.toml",
        pdf2zh_bin=str(fake_bin),
        public_base_url="",
        max_concurrent=1,
    )

    completed_task_id = None
    mono_rel_url = None
    dual_rel_url = None

    async with _asgi_client(settings) as client:
        # 1. Health check works without auth
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        # 2. Unauthenticated / wrong-token MCP requests return 401
        unauth = await _mcp_rpc(client, None, "tools/list")
        assert unauth.status_code == 401

        wrong = await _mcp_rpc(client, "wrong-token", "tools/list")
        assert wrong.status_code == 401

        # 3. Authenticated tools/list lists our 5 clean tools
        tools_resp = await _mcp_rpc(client, token, "tools/list")
        assert tools_resp.status_code == 200
        tools_data = _extract_jsonrpc(tools_resp)
        tool_names = {t["name"] for t in tools_data["result"]["tools"]}
        assert tool_names == {
            "list_services",
            "create_upload_url",
            "submit_translation",
            "get_task",
            "cancel_task",
        }

        # 4. list_services returns configured + keyless services with no secrets
        svc_resp = await _mcp_rpc(
            client,
            token,
            "tools/call",
            {"name": "list_services", "arguments": {}},
            req_id=2,
        )
        assert svc_resp.status_code == 200
        svc_data = _extract_tool_json(_extract_jsonrpc(svc_resp))
        svc_names = {s["name"] for s in svc_data["services"]}
        assert {"DeepSeek", "OpenAICompatible", "Google", "Bing", "SiliconFlowFree"}.issubset(
            svc_names
        )
        assert svc_data["default_service"] == "DeepSeek"
        assert svc_data["services"][0]["name"] == "DeepSeek"
        assert svc_data["services"][0]["is_default"] is True
        assert svc_data["upload_endpoint"]["direct_url"] == "/upload"
        assert svc_data["upload_endpoint"]["method"] == "POST"
        assert svc_data["upload_endpoint"]["multipart_field"] == "file"
        assert "sk-test-deepseek-secret" not in svc_resp.text
        assert "sk-test-compat-secret" not in svc_resp.text

        # 5. Upload PDF requires auth and validates PDF header
        unauth_up = await client.post("/upload", content=FAKE_PDF)
        assert unauth_up.status_code == 401

        bad_up = await client.post(
            "/upload",
            content=b"not a pdf",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert bad_up.status_code == 400

        good_up = await client.post(
            "/upload",
            files={"file": ("paper.pdf", FAKE_PDF, "application/pdf")},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert good_up.status_code == 201
        upload_id = good_up.json()["upload_id"]

        # 6. Submit translation with DeepSeek
        sub_resp = await _mcp_rpc(
            client,
            token,
            "tools/call",
            {
                "name": "submit_translation",
                "arguments": {
                    "service": "DeepSeek",
                    "upload_id": upload_id,
                    "lang_in": "en",
                    "lang_out": "zh-CN",
                    "pages": "1-2",
                },
            },
            req_id=3,
        )
        assert sub_resp.status_code == 200
        sub_data = _extract_tool_json(_extract_jsonrpc(sub_resp))
        completed_task_id = sub_data["task_id"]
        assert sub_data["status"] == "queued"

        # 7. Poll get_task until completed
        task_state = None
        for idx in range(50):
            poll_resp = await _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "get_task", "arguments": {"task_id": completed_task_id}},
                req_id=10 + idx,
            )
            task_state = _extract_tool_json(_extract_jsonrpc(poll_resp))
            if task_state["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)

        assert task_state is not None
        assert task_state["status"] == "completed", task_state
        assert task_state["progress"] == 100
        mono_rel_url = task_state["files"]["mono"]["download_url"]
        dual_rel_url = task_state["files"]["dual"]["download_url"]

        # 8. Download mono & dual PDFs without Bearer auth (protected by random token)
        dl_mono = await client.get(mono_rel_url)
        assert dl_mono.status_code == 200
        assert dl_mono.headers["content-type"].startswith("application/pdf")
        assert b"--deepseek" in dl_mono.content

        dl_dual = await client.get(dual_rel_url)
        assert dl_dual.status_code == 200

        # Invalid token or trying to read input.pdf is blocked
        assert (await client.get("/downloads/badtoken/input-mono.pdf")).status_code == 404
        dl_token = mono_rel_url.split("/")[2]
        assert (await client.get(f"/downloads/{dl_token}/input.pdf")).status_code == 404

        # 9. Switch to another service (OpenAICompatible) without passing any API key
        up2 = await client.post(
            "/upload",
            content=FAKE_PDF,
            headers={"Authorization": f"Bearer {token}"},
        )
        assert up2.status_code == 201
        sub2_resp = await _mcp_rpc(
            client,
            token,
            "tools/call",
            {
                "name": "submit_translation",
                "arguments": {
                    "service": "OpenAICompatible",
                    "model": "kimi-k3.1-pro",
                    "upload_id": up2.json()["upload_id"],
                    "lang_out": "zh-CN",
                },
            },
            req_id=100,
        )
        task2_id = _extract_tool_json(_extract_jsonrpc(sub2_resp))["task_id"]
        s2 = None
        for idx in range(50):
            p2 = await _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "get_task", "arguments": {"task_id": task2_id}},
                req_id=110 + idx,
            )
            s2 = _extract_tool_json(_extract_jsonrpc(p2))
            if s2["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
        assert s2 is not None and s2["status"] == "completed", s2
        assert s2["model"] == "kimi-k3.1-pro"
        dl2 = await client.get(s2["files"]["mono"]["download_url"])
        assert dl2.status_code == 200
        assert b"--openaicompatible model=kimi-k3.1-pro" in dl2.content

        # 9b. Submit via file_base64 directly over MCP
        sub3_resp = await _mcp_rpc(
            client,
            token,
            "tools/call",
            {
                "name": "submit_translation",
                "arguments": {
                    "service": "Google",
                    "file_base64": base64.b64encode(FAKE_PDF).decode("ascii"),
                    "lang_out": "zh-CN",
                },
            },
            req_id=150,
        )
        task3_id = _extract_tool_json(_extract_jsonrpc(sub3_resp))["task_id"]
        s3 = None
        for idx in range(50):
            p3 = await _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "get_task", "arguments": {"task_id": task3_id}},
                req_id=160 + idx,
            )
            s3 = _extract_tool_json(_extract_jsonrpc(p3))
            if s3["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
        assert s3 is not None and s3["status"] == "completed", s3

        # 9c. Gateway-friendly presigned upload URL (no Bearer header required, single-use)
        pre_resp = await _mcp_rpc(
            client,
            token,
            "tools/call",
            {"name": "create_upload_url", "arguments": {}},
            req_id=180,
        )
        pre_data = _extract_tool_json(_extract_jsonrpc(pre_resp))
        assert pre_data["auth_required"] is False
        pre_url = pre_data["upload_url"]
        assert pre_url.startswith("/uploads/")

        # Upload without Authorization header succeeds
        up_pre = await client.post(
            pre_url,
            files={"file": ("gateway.pdf", FAKE_PDF, "application/pdf")},
        )
        assert up_pre.status_code == 201
        assert up_pre.json()["upload_id"] == pre_data["upload_id"]

        # Reusing the same presigned URL fails (single-use)
        up_pre_again = await client.post(
            pre_url,
            files={"file": ("gateway.pdf", FAKE_PDF, "application/pdf")},
        )
        assert up_pre_again.status_code == 401

        # Submit translation omitting 'service' -> uses configured default_service (DeepSeek)
        sub4_resp = await _mcp_rpc(
            client,
            token,
            "tools/call",
            {
                "name": "submit_translation",
                "arguments": {
                    "upload_id": pre_data["upload_id"],
                    "lang_out": "zh-CN",
                },
            },
            req_id=181,
        )
        task4_data = _extract_tool_json(_extract_jsonrpc(sub4_resp))
        assert task4_data["service"] == "DeepSeek"
        task4_id = task4_data["task_id"]
        s4 = None
        for idx in range(50):
            p4 = await _mcp_rpc(
                client,
                token,
                "tools/call",
                {"name": "get_task", "arguments": {"task_id": task4_id}},
                req_id=182 + idx,
            )
            s4 = _extract_tool_json(_extract_jsonrpc(p4))
            if s4["status"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
        assert s4 is not None and s4["status"] == "completed", s4

    # 10. Simulate container restart: new app instance using the same output_dir
    async with _asgi_client(settings) as client2:
        poll_after_restart = await _mcp_rpc(
            client2,
            token,
            "tools/call",
            {"name": "get_task", "arguments": {"task_id": completed_task_id}},
            req_id=200,
        )
        state_after = _extract_tool_json(_extract_jsonrpc(poll_after_restart))
        assert state_after["status"] == "completed"
        assert state_after["files"]["mono"]["download_url"] == mono_rel_url

        dl_after = await client2.get(mono_rel_url)
        assert dl_after.status_code == 200
        assert b"--deepseek" in dl_after.content


async def test_cancel_running_task_frees_slot(tmp_path: Path):
    slow_bin = tmp_path / "slow_pdf2zh.py"
    slow_bin.write_text(
        f"#!{sys.executable}\nimport time\nprint('Downloading assets...', flush=True)\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    slow_bin.chmod(slow_bin.stat().st_mode | stat.S_IEXEC)

    settings = ServerSettings(
        bearer_token="cancel-test-token",
        host="127.0.0.1",
        port=8000,
        output_dir=tmp_path / "output",
        config_file=tmp_path / "missing.toml",
        default_user_config_file=tmp_path / "missing2.toml",
        pdf2zh_bin=str(slow_bin),
        max_concurrent=1,
    )

    async with _asgi_client(settings) as client:
        sub = await _mcp_rpc(
            client,
            "cancel-test-token",
            "tools/call",
            {
                "name": "submit_translation",
                "arguments": {
                    "file_base64": base64.b64encode(FAKE_PDF).decode("ascii"),
                    "lang_out": "zh-CN",
                },
            },
            req_id=1,
        )
        task_id = _extract_tool_json(_extract_jsonrpc(sub))["task_id"]
        await asyncio.sleep(0.15)

        cancel_resp = await _mcp_rpc(
            client,
            "cancel-test-token",
            "tools/call",
            {"name": "cancel_task", "arguments": {"task_id": task_id}},
            req_id=2,
        )
        cancelled = _extract_tool_json(_extract_jsonrpc(cancel_resp))
        assert cancelled["status"] == "cancelled"

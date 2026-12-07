"""MCP tools and Starlette ASGI application for pdf2zh-mcp."""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route

from pdf2zh_mcp.security import BearerAuthMiddleware, SecurityError, validate_url_ssrf
from pdf2zh_mcp.services import discover_available_services, resolve_service
from pdf2zh_mcp.settings import ServerSettings
from pdf2zh_mcp.tasks import TaskManager

logger = logging.getLogger(__name__)


def create_app(settings: ServerSettings | None = None) -> Any:
    """Create the ASGI application combining Streamable HTTP MCP and HTTP utility routes."""
    cfg = settings or ServerSettings.from_env()
    task_manager = TaskManager(cfg)

    if cfg.allowed_hosts:
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(cfg.allowed_hosts),
        )
    else:
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        )

    mcp = FastMCP(
        name="pdf2zh-mcp",
        stateless_http=True,
        streamable_http_path="/mcp",
        transport_security=transport_security,
    )

    def _available_services():
        return discover_available_services(
            config_file=cfg.config_file,
            default_user_config_file=cfg.default_user_config_file,
            allowed_services=cfg.allowed_services,
        )

    @mcp.tool(
        name="list_services",
        description=(
            "List translation services currently available on the server. "
            "Returns configured services (from server config/env) plus keyless services "
            "such as Google, Bing, and SiliconFlowFree. Never exposes API keys."
        ),
    )
    def list_services() -> dict[str, Any]:
        services = _available_services()
        return {
            "services": [svc.to_dict() for svc in services],
            "count": len(services),
        }

    @mcp.tool(
        name="submit_translation",
        description=(
            "Submit an asynchronous PDF translation task and immediately return a task_id. "
            "Provide either 'file_url' (http/https URL to a PDF) OR 'upload_id' "
            "(obtained from POST /upload). Use 'list_services' first to pick a valid 'service'. "
            "Optionally pass 'model' to override the default model configured for that service. "
            "Poll 'get_task' with the returned task_id for progress and download URLs."
        ),
    )
    async def submit_translation(
        service: str,
        lang_out: str = "zh-CN",
        lang_in: str = "auto",
        file_url: str | None = None,
        upload_id: str | None = None,
        pages: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        available = _available_services()
        resolved_service = resolve_service(service, available)

        clean_url: str | None = None
        if file_url is not None:
            clean_url = await validate_url_ssrf(
                file_url, allow_private_ips=cfg.allow_private_ips
            )

        record = task_manager.submit_task(
            service=resolved_service,
            lang_in=lang_in,
            lang_out=lang_out,
            pages=pages,
            model=model,
            file_url=clean_url,
            upload_id=upload_id,
        )
        return record.to_public_dict(cfg.public_base_url)

    @mcp.tool(
        name="get_task",
        description=(
            "Get the status, progress, error message, and download URLs (mono and dual PDFs) "
            "for a translation task created by 'submit_translation'."
        ),
    )
    def get_task(task_id: str) -> dict[str, Any]:
        record = task_manager.get_task(task_id)
        if record is None:
            raise ValueError(f"Task not found: {task_id}")
        return record.to_public_dict(cfg.public_base_url)

    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def upload_endpoint(request: Request) -> JSONResponse:
        content_type = request.headers.get("content-type", "").lower()
        try:
            if "multipart/form-data" in content_type:
                form = await request.form()
                uploaded = form.get("file")
                if uploaded is None or not hasattr(uploaded, "read"):
                    return JSONResponse(
                        {"error": "Missing multipart form field 'file'"},
                        status_code=400,
                    )
                data = await uploaded.read()
                filename = getattr(uploaded, "filename", None) or "upload.pdf"
            else:
                data = await request.body()
                filename = "upload.pdf"

            upload_id, size_bytes = task_manager.save_uploaded_pdf(data)
            return JSONResponse(
                {
                    "upload_id": upload_id,
                    "filename": filename,
                    "size_bytes": size_bytes,
                },
                status_code=201,
            )
        except ValueError as exc:
            status_code = 413 if "exceeds maximum" in str(exc) else 400
            return JSONResponse({"error": str(exc)}, status_code=status_code)

    async def download_endpoint(request: Request) -> Any:
        token = request.path_params.get("token", "")
        filename = request.path_params.get("filename", "")
        file_path = task_manager.resolve_download(token, filename)
        if file_path is None:
            return JSONResponse({"error": "File not found"}, status_code=404)
        return FileResponse(
            path=file_path,
            media_type="application/pdf",
            filename=file_path.name,
        )

    mcp_http_app = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        async with mcp.session_manager.run():
            logger.info(
                "pdf2zh-mcp started (max_concurrent=%d, output_dir=%s)",
                cfg.max_concurrent,
                cfg.output_dir,
            )
            try:
                yield
            finally:
                await task_manager.shutdown()
                logger.info("pdf2zh-mcp stopped")

    starlette_app = Starlette(
        routes=[
            Route("/health", health_endpoint, methods=["GET"]),
            Route("/upload", upload_endpoint, methods=["POST"]),
            Route("/downloads/{token:str}/{filename:str}", download_endpoint, methods=["GET"]),
            Mount("/", app=mcp_http_app),
        ],
        lifespan=lifespan,
    )

    # Expose task_manager for testing/inspection
    starlette_app.state.task_manager = task_manager
    starlette_app.state.settings = cfg

    return BearerAuthMiddleware(
        starlette_app,
        expected_token=cfg.bearer_token,
        protected_prefixes=("/mcp", "/upload"),
    )

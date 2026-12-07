"""MCP tools and Starlette ASGI application for pdf2zh-mcp."""

from __future__ import annotations

import base64
import binascii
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

    upload_url = f"{cfg.public_base_url}/upload" if cfg.public_base_url else "/upload"

    @mcp.tool(
        name="list_services",
        description=(
            "List translation services currently available on the server, ordered with the server's "
            "default configured service first, plus upload instructions for local PDF files. "
            "If the user did not specify a translation service, prefer 'default_service' "
            "(or omit 'service' in submit_translation). Never exposes API keys."
        ),
    )
    def list_services() -> dict[str, Any]:
        services = _available_services()
        default_svc = next((svc.name for svc in services if svc.is_default), None)
        return {
            "default_service": default_svc,
            "services": [svc.to_dict() for svc in services],
            "count": len(services),
            "upload_endpoint": {
                "recommended": "Call the 'create_upload_url' MCP tool to get a single-use, no-auth upload URL (works behind MCP gateways such as Magpie).",
                "direct_url": upload_url,
                "method": "POST",
                "direct_auth": "Direct POST /upload requires the server's own MCP_BEARER_TOKEN (not a gateway token); use 'create_upload_url' if connecting via a gateway.",
                "multipart_field": "file",
                "raw_content_type": "application/pdf",
                "response_field": "upload_id",
            },
        }

    @mcp.tool(
        name="create_upload_url",
        description=(
            "Create a single-use, short-lived (15 min) presigned HTTP upload URL for uploading a "
            "local PDF file WITHOUT needing a Bearer token (recommended when connecting through an "
            "MCP gateway like Magpie). Upload the PDF via HTTP POST to the returned 'upload_url' "
            "using multipart/form-data field 'file' (or raw application/pdf body), then pass the "
            "returned 'upload_id' to 'submit_translation'."
        ),
    )
    def create_upload_url() -> dict[str, Any]:
        upload_id, upload_token, ttl_seconds = task_manager.create_presigned_upload()
        rel_path = f"/uploads/{upload_token}"
        full_url = f"{cfg.public_base_url}{rel_path}" if cfg.public_base_url else rel_path
        return {
            "upload_id": upload_id,
            "upload_url": full_url,
            "method": "POST",
            "auth_required": False,
            "multipart_field": "file",
            "raw_content_type": "application/pdf",
            "expires_in_seconds": ttl_seconds,
        }

    @mcp.tool(
        name="submit_translation",
        description=(
            "Submit an asynchronous PDF translation task and immediately return a task_id. "
            "Provide exactly ONE of: "
            "(1) 'file_url': http/https URL to a PDF; "
            "(2) 'upload_id': obtained by calling 'create_upload_url' and POSTing the PDF to that "
            f"single-use URL (no Bearer header needed), or via direct POST {upload_url}; "
            "(3) 'file_base64': base64-encoded PDF bytes (for small PDFs when HTTP upload is unavailable; "
            "prefer file_url or create_upload_url for large files). "
            "If the user did not explicitly specify a 'service', omit 'service' (or use "
            "'default_service' from 'list_services') so the server's configured default engine is used. "
            "Optionally pass 'model' to override the default model configured for that service. "
            "Poll 'get_task' with the returned task_id for progress and download URLs."
        ),
    )
    async def submit_translation(
        service: str | None = None,
        lang_out: str = "zh-CN",
        lang_in: str = "auto",
        file_url: str | None = None,
        upload_id: str | None = None,
        file_base64: str | None = None,
        pages: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        provided_sources = sum(
            1 for item in (file_url, upload_id, file_base64) if item is not None
        )
        if provided_sources != 1:
            raise ValueError(
                "Provide exactly one of 'file_url', 'upload_id', or 'file_base64'"
            )

        available = _available_services()
        resolved_service = resolve_service(service, available)

        clean_url: str | None = None
        effective_upload_id = upload_id
        if file_url is not None:
            clean_url = await validate_url_ssrf(
                file_url, allow_private_ips=cfg.allow_private_ips
            )
        elif file_base64 is not None:
            try:
                raw_bytes = base64.b64decode(file_base64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("Invalid base64 data in 'file_base64'") from exc
            effective_upload_id, _ = task_manager.save_uploaded_pdf(raw_bytes)

        record = task_manager.submit_task(
            service=resolved_service,
            lang_in=lang_in,
            lang_out=lang_out,
            pages=pages,
            model=model,
            file_url=clean_url,
            upload_id=effective_upload_id,
        )
        return record.to_public_dict(cfg.public_base_url)

    @mcp.tool(
        name="get_task",
        description=(
            "Get the status, progress, latest status message, error message, and download URLs "
            "(mono and dual PDFs) for a translation task created by 'submit_translation'."
        ),
    )
    def get_task(task_id: str) -> dict[str, Any]:
        record = task_manager.get_task(task_id)
        if record is None:
            raise ValueError(f"Task not found: {task_id}")
        return record.to_public_dict(cfg.public_base_url)

    @mcp.tool(
        name="cancel_task",
        description=(
            "Cancel a queued, downloading, or running translation task and immediately free "
            "its concurrency slot."
        ),
    )
    async def cancel_task(task_id: str) -> dict[str, Any]:
        record = await task_manager.cancel_task(task_id)
        return record.to_public_dict(cfg.public_base_url)

    async def health_endpoint(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def _read_uploaded_pdf(request: Request) -> tuple[bytes, str]:
        content_type = request.headers.get("content-type", "").lower()
        if "multipart/form-data" in content_type:
            form = await request.form()
            uploaded = form.get("file")
            if uploaded is None or not hasattr(uploaded, "read"):
                raise ValueError("Missing multipart form field 'file'")
            data = await uploaded.read()
            filename = getattr(uploaded, "filename", None) or "upload.pdf"
            return data, filename
        data = await request.body()
        return data, "upload.pdf"

    async def upload_endpoint(request: Request) -> JSONResponse:
        try:
            data, filename = await _read_uploaded_pdf(request)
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

    async def presigned_upload_endpoint(request: Request) -> JSONResponse:
        upload_token = request.path_params.get("upload_token", "")
        try:
            data, filename = await _read_uploaded_pdf(request)
            upload_id, size_bytes = task_manager.consume_presigned_upload(
                upload_token, data
            )
            return JSONResponse(
                {
                    "upload_id": upload_id,
                    "filename": filename,
                    "size_bytes": size_bytes,
                },
                status_code=201,
            )
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)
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
            Route("/uploads/{upload_token:str}", presigned_upload_endpoint, methods=["POST"]),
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

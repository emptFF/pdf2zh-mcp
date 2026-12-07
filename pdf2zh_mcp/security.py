"""Security helpers: Bearer auth middleware, input validation, and SSRF-safe PDF download."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import re
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

_LANG_RE = re.compile(r"^[A-Za-z0-9_-]{2,20}$")
_PAGES_TOKEN_RE = re.compile(r"^([0-9]+-[0-9]+|[0-9]+-|-[0-9]+|[0-9]+)$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
_ID_RE = re.compile(r"^[a-f0-9-]{8,64}$")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}\.pdf$")
_PDF_MAGIC = b"%PDF-"
_MAX_REDIRECTS = 5


class SecurityError(ValueError):
    """Raised when input or URL fails security validation."""


def validate_language_code(value: str, field_name: str = "lang") -> str:
    cleaned = value.strip()
    if not cleaned or not _LANG_RE.match(cleaned):
        raise ValueError(
            f"Invalid {field_name}: {value!r}. Expected language code like 'en', 'zh-CN', or 'auto'."
        )
    return cleaned


def validate_pages(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = "".join(value.split())
    if not cleaned:
        return None
    tokens = cleaned.split(",")
    for token in tokens:
        if not _PAGES_TOKEN_RE.match(token):
            raise ValueError(
                f"Invalid pages specification {value!r}. Only digits, commas, and hyphens are allowed (e.g. '1-3,5')."
            )
    return cleaned


def validate_model_name(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not _MODEL_RE.match(cleaned):
        raise ValueError(
            f"Invalid model name {value!r}. Expected alphanumeric model ID (e.g. 'deepseek-chat', 'Qwen/Qwen2.5-7B-Instruct')."
        )
    return cleaned


def validate_id(value: str, field_name: str = "task_id") -> str:
    cleaned = value.strip()
    if not _ID_RE.match(cleaned):
        raise ValueError(f"Invalid {field_name}: {value!r}")
    return cleaned


def validate_safe_filename(filename: str) -> str:
    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        raise SecurityError("Invalid filename")
    if not _SAFE_FILENAME_RE.match(filename):
        raise SecurityError("Invalid filename")
    return filename


def _is_ip_public(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _resolve_and_verify_host(hostname: str, port: int) -> None:
    """Resolve hostname and reject any private/internal IP address."""
    try:
        # Check if hostname is already a literal IP address
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not _is_ip_public(hostname):
            raise SecurityError(f"URL host {hostname!r} resolves to a non-public IP address")
        return

    try:
        addr_infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SecurityError(f"Unable to resolve host {hostname!r}") from exc

    if not addr_infos:
        raise SecurityError(f"Unable to resolve host {hostname!r}")

    for _, _, _, _, sockaddr in addr_infos:
        ip_str = sockaddr[0]
        if not _is_ip_public(ip_str):
            raise SecurityError(f"URL host {hostname!r} resolves to a non-public IP address")


def validate_url_syntax(url: str) -> tuple[str, str, int]:
    """Validate URL scheme and extract normalized URL, host, and port."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise SecurityError("file_url must use http or https scheme")
    if not parsed.hostname:
        raise SecurityError("file_url must include a valid hostname")
    if parsed.username or parsed.password:
        raise SecurityError("file_url must not include embedded credentials")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return cleaned, parsed.hostname, port


async def validate_url_ssrf(url: str, *, allow_private_ips: bool = True) -> str:
    """Validate URL syntax and optionally enforce public-IP-only DNS resolution."""
    cleaned, hostname, port = validate_url_syntax(url)
    if not allow_private_ips:
        await asyncio.to_thread(_resolve_and_verify_host, hostname, port)
    return cleaned


async def download_pdf_from_url(
    url: str,
    dest_path: Path,
    max_bytes: int,
    timeout_seconds: int = 60,
    allow_private_ips: bool = True,
) -> int:
    """Download a PDF from an HTTP(S) URL with optional SSRF and size protection."""
    current_url = await validate_url_ssrf(url, allow_private_ips=allow_private_ips)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(".pdf.part")

    timeout = httpx.Timeout(timeout_seconds, connect=15.0)
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout) as client:
            for redirect_count in range(_MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise SecurityError("Redirect response missing Location header")
                        if redirect_count >= _MAX_REDIRECTS:
                            raise SecurityError("Too many HTTP redirects")
                        next_url = urljoin(current_url, location)
                        current_url = await validate_url_ssrf(
                            next_url, allow_private_ips=allow_private_ips
                        )
                        continue

                    if response.status_code >= 400:
                        raise ValueError(
                            f"Failed to download PDF: HTTP {response.status_code}"
                        )

                    content_length = response.headers.get("content-length")
                    if content_length:
                        try:
                            if int(content_length) > max_bytes:
                                raise ValueError(
                                    f"File exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB"
                                )
                        except ValueError as exc:
                            if "exceeds maximum" in str(exc):
                                raise

                    total_bytes = 0
                    header_buf = bytearray()
                    with tmp_path.open("wb") as fh:
                        async for chunk in response.aiter_bytes(chunk_size=65536):
                            if not chunk:
                                continue
                            total_bytes += len(chunk)
                            if total_bytes > max_bytes:
                                raise ValueError(
                                    f"File exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB"
                                )
                            if len(header_buf) < len(_PDF_MAGIC):
                                need = len(_PDF_MAGIC) - len(header_buf)
                                header_buf.extend(chunk[:need])
                            fh.write(chunk)

                    if total_bytes == 0 or not bytes(header_buf).startswith(_PDF_MAGIC):
                        raise ValueError("Downloaded file is not a valid PDF (missing %PDF- header)")

                    tmp_path.replace(dest_path)
                    return total_bytes
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    raise SecurityError("Too many HTTP redirects")


def verify_bearer_token(authorization_header: str | None, expected_token: str) -> bool:
    """Verify an Authorization: Bearer <token> header in constant time."""
    if not authorization_header:
        return False
    parts = authorization_header.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(provided, expected_token)


class BearerAuthMiddleware:
    """Pure ASGI middleware enforcing Bearer token auth on protected path prefixes."""

    def __init__(
        self,
        app: ASGIApp,
        expected_token: str,
        protected_prefixes: tuple[str, ...] = ("/mcp", "/upload"),
    ) -> None:
        self.app = app
        self.expected_token = expected_token
        self.protected_prefixes = protected_prefixes

    def _is_protected(self, path: str) -> bool:
        for prefix in self.protected_prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        if not self._is_protected(path):
            await self.app(scope, receive, send)
            return

        auth_header: str | None = None
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                auth_header = value.decode("latin-1")
                break

        if not verify_bearer_token(auth_header, self.expected_token):
            logger.warning("Unauthorized request to %s", path)
            response = JSONResponse(
                {"error": "Unauthorized", "detail": "Valid Bearer token required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)

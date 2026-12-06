"""Server configuration loaded from environment variables."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"Environment variable {name} must be >= {minimum}, got {value}")
    return value


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Environment variable {name} must be a boolean, got {raw!r}")


@dataclass(frozen=True)
class ServerSettings:
    bearer_token: str
    host: str = "0.0.0.0"
    port: int = 8000
    output_dir: Path = Path("/app/pdf2zh_files")
    config_file: Path | None = None
    default_user_config_file: Path = Path.home() / ".config" / "pdf2zh" / "config.v3.toml"
    pdf2zh_bin: str = "pdf2zh"
    public_base_url: str = ""
    max_concurrent: int = 1
    max_file_size_bytes: int = 50 * 1024 * 1024
    download_timeout_seconds: int = 60
    task_timeout_seconds: int = 1800
    allowed_services: tuple[str, ...] | None = None
    allowed_hosts: tuple[str, ...] | None = None
    allow_private_ips: bool = True
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> ServerSettings:
        token = os.environ.get("MCP_BEARER_TOKEN", "").strip()
        if not token:
            raise ValueError(
                "MCP_BEARER_TOKEN environment variable is required and cannot be empty"
            )

        config_file_raw = os.environ.get("PDF2ZH_CONFIG_FILE", "").strip()
        config_file = Path(config_file_raw) if config_file_raw else None

        allowed_raw = os.environ.get("MCP_ALLOWED_SERVICES", "").strip()
        allowed_services: tuple[str, ...] | None = None
        if allowed_raw:
            items = tuple(s.strip() for s in allowed_raw.split(",") if s.strip())
            if items:
                allowed_services = items

        allowed_hosts_raw = os.environ.get("MCP_ALLOWED_HOSTS", "").strip()
        allowed_hosts: tuple[str, ...] | None = None
        if allowed_hosts_raw:
            host_items = tuple(s.strip() for s in allowed_hosts_raw.split(",") if s.strip())
            if host_items:
                allowed_hosts = host_items

        public_base = os.environ.get("MCP_PUBLIC_BASE_URL", "").strip().rstrip("/")
        max_mb = _env_int("MCP_MAX_FILE_SIZE_MB", default=50, minimum=1)

        return cls(
            bearer_token=token,
            host=os.environ.get("MCP_HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=_env_int("MCP_PORT", default=8000, minimum=1),
            output_dir=Path(
                os.environ.get("MCP_OUTPUT_DIR", "/app/pdf2zh_files").strip()
                or "/app/pdf2zh_files"
            ),
            config_file=config_file,
            default_user_config_file=Path.home() / ".config" / "pdf2zh" / "config.v3.toml",
            pdf2zh_bin=os.environ.get("PDF2ZH_BIN", "pdf2zh").strip() or "pdf2zh",
            public_base_url=public_base,
            max_concurrent=_env_int("MCP_MAX_CONCURRENT", default=1, minimum=1),
            max_file_size_bytes=max_mb * 1024 * 1024,
            download_timeout_seconds=_env_int(
                "MCP_DOWNLOAD_TIMEOUT_SECONDS", default=60, minimum=5
            ),
            task_timeout_seconds=_env_int(
                "MCP_TASK_TIMEOUT_SECONDS", default=1800, minimum=30
            ),
            allowed_services=allowed_services,
            allowed_hosts=allowed_hosts,
            allow_private_ips=_env_bool("MCP_ALLOW_PRIVATE_IPS", default=True),
            log_level=os.environ.get("MCP_LOG_LEVEL", "INFO").strip().upper() or "INFO",
        )


def configure_logging(level: str = "INFO") -> None:
    """Configure root logging with the required [mcp] prefix."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s %(levelname)s [mcp] %(name)s: %(message)s",
        force=True,
    )

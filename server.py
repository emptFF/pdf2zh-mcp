"""Entrypoint for running pdf2zh-mcp with uvicorn."""

from __future__ import annotations

import logging
import sys

import uvicorn

from pdf2zh_mcp.app import create_app
from pdf2zh_mcp.settings import ServerSettings, configure_logging


def main() -> None:
    try:
        settings = ServerSettings.from_env()
    except ValueError as exc:
        configure_logging("INFO")
        logging.getLogger("pdf2zh_mcp").error("Startup configuration error: %s", exc)
        sys.exit(1)

    configure_logging(settings.log_level)
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=True,
    )


if __name__ == "__main__":
    main()

#!/usr/bin/env sh
# Install an isolated Python 3.12 + virtual environment inside /opt/mcp
# so upgrading the upstream pdfmathtranslate-next image will not break MCP.
#
# Run inside the container (or with /docker-app/pdf-to-zh/mcp mounted at /opt/mcp):
#   docker run --rm -v /docker-app/pdf-to-zh/mcp:/opt/mcp \
#     awwaawwa/pdfmathtranslate-next /bin/sh /opt/mcp/scripts/setup_env.sh

set -eu

MCP_DIR="${MCP_DIR:-/opt/mcp}"
export UV_PYTHON_INSTALL_DIR="${MCP_DIR}/python"

echo "[mcp] Installing isolated Python 3.12 into ${UV_PYTHON_INSTALL_DIR}..."
uv python install 3.12

echo "[mcp] Creating virtual environment at ${MCP_DIR}/.venv..."
uv venv --python 3.12 "${MCP_DIR}/.venv"

echo "[mcp] Installing dependencies from ${MCP_DIR}/pyproject.toml..."
uv pip install --python "${MCP_DIR}/.venv/bin/python" -e "${MCP_DIR}"

echo "[mcp] Done. Start server with: ${MCP_DIR}/.venv/bin/python ${MCP_DIR}/server.py"

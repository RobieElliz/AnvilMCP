#!/usr/bin/env bash
set -euo pipefail

# Portable macOS / Linux installer for AnvilMCP client
DEST_DIR="${ANVIL_HOME:-$HOME/.anvil-mcp}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "$DEST_DIR"

if command -v uv >/dev/null 2>&1; then
  uv venv "$DEST_DIR/.venv"
  uv pip install --python "$DEST_DIR/.venv/bin/python" -e "$SCRIPT_DIR"
else
  python3 -m venv "$DEST_DIR/.venv"
  "$DEST_DIR/.venv/bin/pip" install --upgrade pip
  "$DEST_DIR/.venv/bin/pip" install -e "$SCRIPT_DIR"
fi

cat <<EOF

Installed anvil-mcp to: $DEST_DIR/.venv/bin/anvil-mcp
Add this entry to your MCP client config (e.g. mcp_config.json):

  "anvil-mcp": {
    "command": "$DEST_DIR/.venv/bin/anvil-mcp",
    "args": [],
    "env": {
      "ANVIL_WORKER_URLS": "http://127.0.0.1:8787",
      "ANVIL_API_TOKEN": "<PASTE_YOUR_ANVIL_API_TOKEN>"
    }
  }

EOF

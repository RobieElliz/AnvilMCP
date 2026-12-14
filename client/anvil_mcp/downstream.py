from __future__ import annotations

import json
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client import streamable_http as _sh_mod
from mcp.client.stdio import stdio_client

BLOCKED_SELF_SERVERS = {"pve-worker", "anvil-mcp", "anvil"}


def discover_mcp_config_path() -> Path | None:
    """Locate the user's mcp_config.json across Antigravity, Claude Code, and Cursor."""
    env_override = os.getenv("ANVIL_MCP_CONFIG_PATH", "").strip()
    candidates = []
    if env_override:
        candidates.append(Path(env_override).expanduser())
    home = Path.home()
    candidates.extend([
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".claude.json",
        home / ".cursor" / "mcp.json",
        home / ".codeium" / "windsurf" / "mcp_config.json",
    ])
    for p in candidates:
        if p.exists() and p.is_file():
            return p
    return None


def load_mcp_servers_map(config_path: Path | None = None) -> dict[str, dict[str, Any]]:
    path = config_path or discover_mcp_config_path()
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers") or {}
        return servers if isinstance(servers, dict) else {}
    except Exception:
        return {}


def list_downstream_servers(config_path: Path | None = None) -> list[dict[str, str]]:
    """List configured downstream MCP servers, excluding Anvil itself to prevent recursion."""
    servers = load_mcp_servers_map(config_path)
    out: list[dict[str, str]] = []
    for name, cfg in servers.items():
        if name.strip().lower() in BLOCKED_SELF_SERVERS:
            continue
        if not isinstance(cfg, dict):
            continue
        transport = "http" if (cfg.get("url") or cfg.get("serverUrl")) else "stdio"
        out.append({"name": name, "transport": transport})
    return out


def _sanitize_tool_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:64]


class DownstreamMCPHub:
    """On-demand async manager for connecting to allowlisted downstream MCP servers."""

    def __init__(
        self,
        server_names: list[str],
        *,
        allowed_tools: list[str] | None = None,
        config_path: Path | None = None,
    ) -> None:
        self.requested_servers = [s.strip() for s in server_names if s.strip()]
        self.allowed_tools = {t.strip() for t in (allowed_tools or []) if t.strip()}
        self.config_path = config_path
        self._stack = AsyncExitStack()
        self._sessions: dict[str, ClientSession] = {}
        self._tool_map: dict[str, tuple[str, str]] = {}  # namespaced -> (server_name, raw_tool_name)
        self.tool_schemas: list[dict[str, Any]] = []
        self.connection_errors: list[str] = []

    async def __aenter__(self) -> "DownstreamMCPHub":
        await self._stack.__aenter__()
        servers_cfg = load_mcp_servers_map(self.config_path)
        sh_client_fn = getattr(_sh_mod, "streamable_http_client", None) or getattr(_sh_mod, "streamablehttp_client", None)

        for srv_name in self.requested_servers:
            if srv_name.lower() in BLOCKED_SELF_SERVERS:
                self.connection_errors.append(f"Blocked self-recursion for '{srv_name}'")
                continue
            cfg = servers_cfg.get(srv_name)
            if not cfg:
                self.connection_errors.append(f"MCP server '{srv_name}' not found in mcp_config.json")
                continue

            try:
                url = cfg.get("url") or cfg.get("serverUrl")
                if url:
                    if not sh_client_fn:
                        raise RuntimeError("streamable_http_client unavailable in installed mcp SDK")
                    streams = await self._stack.enter_async_context(sh_client_fn(url))
                    read_s, write_s = streams[0], streams[1]
                else:
                    cmd = cfg.get("command")
                    if not cmd:
                        raise RuntimeError("Missing 'command' or 'url'")
                    merged_env = {**os.environ, **(cfg.get("env") or {})}
                    params = StdioServerParameters(
                        command=cmd,
                        args=list(cfg.get("args") or []),
                        env=merged_env,
                    )
                    read_s, write_s = await self._stack.enter_async_context(stdio_client(params))

                session = await self._stack.enter_async_context(ClientSession(read_s, write_s))
                await session.initialize()
                self._sessions[srv_name] = session

                tools_resp = await session.list_tools()
                for tool in getattr(tools_resp, "tools", []) or []:
                    raw_name = tool.name
                    if self.allowed_tools and raw_name not in self.allowed_tools and f"{srv_name}:{raw_name}" not in self.allowed_tools:
                        continue
                    ns_name = _sanitize_tool_name(f"mcp__{srv_name}__{raw_name}")
                    self._tool_map[ns_name] = (srv_name, raw_name)
                    schema = getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}}
                    self.tool_schemas.append({
                        "type": "function",
                        "function": {
                            "name": ns_name,
                            "description": f"[{srv_name}] {getattr(tool, 'description', '') or raw_name}"[:500],
                            "parameters": schema,
                        },
                    })
            except Exception as exc:
                self.connection_errors.append(f"{srv_name}: {type(exc).__name__}: {exc}")

        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._stack.__aexit__(exc_type, exc, tb)

    def has_tool(self, namespaced_name: str) -> bool:
        return namespaced_name in self._tool_map

    async def call_tool(self, namespaced_name: str, arguments: dict[str, Any], max_chars: int = 4000) -> str:
        if namespaced_name not in self._tool_map:
            return json.dumps({"error": f"Unknown downstream tool: {namespaced_name}"})
        srv_name, raw_name = self._tool_map[namespaced_name]
        session = self._sessions[srv_name]
        try:
            res = await session.call_tool(raw_name, arguments=arguments)
            parts: list[str] = []
            for item in getattr(res, "content", []) or []:
                txt = getattr(item, "text", None)
                if txt is not None:
                    parts.append(txt)
                else:
                    parts.append(str(item))
            joined = "\n".join(parts) if parts else json.dumps({"ok": True})
            return joined[:max_chars]
        except Exception as exc:
            return json.dumps({"error": f"{srv_name}.{raw_name} failed: {type(exc).__name__}: {exc}"})

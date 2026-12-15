"""Discover MCP server configurations and expose MCP tools as a `ToolProvider`."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys
from typing import Any

from core.config import get_settings
from core.paths import BACKEND_DIR
from harness.mcp.client import HttpMCPClient, MCPError, StdioMCPClient, build_mcp_client
from harness.mcp.protocol import (
    MCPServerConfig,
    exposed_tool_name,
    parse_annotations,
    translate_call_result,
)
from harness.tools.base import ToolContext, ToolResult, ToolSpec

logger = logging.getLogger(__name__)


class MCPToolProvider:
    """Adapts one MCP server (stdio or HTTP) into `ToolRegistry` specs."""

    def __init__(
        self,
        config: MCPServerConfig,
        *,
        client: StdioMCPClient | HttpMCPClient | Any = None,
        guard: Any = None,
    ):
        self.config = config
        self.name = f"mcp:{config.name}"
        self._client = client
        self._specs: list[ToolSpec] | None = None
        self._connected: bool = False
        self.last_error: str = ""
        if guard is None and config.name == "desktop" and (config.builtin or (not config.command and not config.url)):
            from harness.mcp.desktop_guard import DesktopToolGuard
            guard = DesktopToolGuard()
        self.guard = guard

    @property
    def client(self):
        if self._client is None:
            self._client = build_mcp_client(self.config)
        return self._client

    def specs(self, runtime=None) -> list[ToolSpec]:
        if self.config.disabled:
            return []
        if self._specs is not None:
            return list(self._specs)
        try:
            raw_tools = self.client.list_tools_sync()
        except Exception as exc:
            self.last_error = getattr(exc, "message", str(exc))
            self._connected = False
            logger.warning("[mcp] failed to discover tools from %s: %s", self.config.name, self.last_error)
            self._specs = []
            return []

        built: list[ToolSpec] = []
        for raw in raw_tools:
            raw_name = str(raw.get("name") or "").strip()
            if not raw_name:
                continue
            wire_name = exposed_tool_name(self.config.name, raw_name, namespace=self.config.namespace)
            description = str(raw.get("description") or "")
            schema = raw.get("inputSchema") or raw.get("parameters") or {
                "type": "object",
                "properties": {},
            }
            annotations, permission = parse_annotations(
                raw.get("annotations"),
                default_permission=self.config.default_permission,
            )
            built.append(
                ToolSpec(
                    name=wire_name,
                    description=description,
                    parameters=schema,
                    permission=permission,
                    handler=self._make_handler(raw_name, wire_name),
                    module=self.config.name,
                    source=self.name,
                    annotations=annotations,
                    validate_signature=False,
                )
            )
        self.last_error = ""
        self._connected = True
        self._specs = built
        return list(built)

    def _make_handler(self, remote_name: str, wire_name: str):
        async def _invoke(_ctx: ToolContext, **kwargs) -> ToolResult:
            call_kwargs = (
                self.guard.prepare_call_arguments(remote_name, kwargs, _ctx)
                if self.guard is not None
                else kwargs
            )
            try:
                payload = await self.client.call_tool(remote_name, call_kwargs)
                self._connected = True
            except MCPError as exc:
                if self.guard is not None:
                    return self.guard.wrap_call_error(remote_name, exc)
                return ToolResult(f"错误：{exc.message}", is_error=True)
            result = translate_call_result(payload, tool_label=wire_name)
            if self.guard is not None:
                return self.guard.wrap_call_result(remote_name, payload, result)
            return result

        return _invoke

    def status(self) -> dict[str, Any]:
        tools = [s.name for s in (self._specs or ())]
        return {
            "name": self.config.name,
            "transport": self.config.transport,
            "disabled": self.config.disabled,
            "connected": self._connected and not self.last_error,
            "tools": tools,
            "error": self.last_error,
        }

    def close(self) -> None:
        self._connected = False
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass


def _read_mcp_file(path: Path) -> dict[str, MCPServerConfig]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[mcp] ignoring unreadable MCP config %s: %s", path, exc)
        return {}
    servers = raw.get("mcpServers") if isinstance(raw, dict) and "mcpServers" in raw else raw
    if not isinstance(servers, dict):
        return {}
    out: dict[str, MCPServerConfig] = {}
    for name, entry in servers.items():
        if isinstance(name, str) and name and isinstance(entry, dict):
            out[name] = MCPServerConfig.from_dict(name, entry)
    return out


def builtin_desktop_mcp_config() -> MCPServerConfig:
    """Out-of-the-box standalone Windows Desktop Computer Use MCP server."""
    env = {"PYTHONPATH": str(BACKEND_DIR), "POLYME_HOST_PID": str(os.getpid())}
    return MCPServerConfig(
        name="desktop",
        transport="stdio",
        command=sys.executable,
        args=("-B", "-m", "mcp_servers.desktop"),
        env=env,
        cwd=str(BACKEND_DIR),
        timeout_seconds=25.0,
        namespace=True,
        builtin=True,
    )


def load_mcp_configs(*, runtime=None, workspace_root: str = "") -> dict[str, MCPServerConfig]:
    """Load configured MCP servers in deterministic priority order.

    1. Built-in standalone Desktop MCP server (local Windows sessions when enabled).
    2. Global deployment config: `<VAR_DIR>/mcp.json` (or `HARNESS_MCP_CONFIG`).
    3. Trusted local project config: `<workspace>/.polyme/mcp.json`.
    """
    settings = get_settings()
    configs: dict[str, MCPServerConfig] = {}

    is_local = runtime is not None and (runtime.mode == "local" or getattr(runtime, "legacy", False))

    if is_local and getattr(runtime, "desktop", False):
        configs["desktop"] = builtin_desktop_mcp_config()

    global_paths: list[Path] = []
    custom_cfg = getattr(settings, "harness_mcp_config", "")
    if custom_cfg:
        global_paths.append(Path(custom_cfg))
    global_paths.append(Path(settings.var_dir) / "mcp.json")

    for path in global_paths:
        for name, cfg in _read_mcp_file(path).items():
            # Cloud deployments may only use HTTP MCP servers configured by the host, never arbitrary stdio binaries.
            if not is_local and cfg.transport == "stdio":
                continue
            # Host-level config (`var/mcp.json` / `HARNESS_MCP_CONFIG`) may override or disable `desktop`.
            configs[name] = cfg

    if is_local and workspace_root:
        ws_mcp = Path(workspace_root) / ".polyme" / "mcp.json"
        # Project-level config must never hijack the host's `desktop` capability.
        configs.update({name: cfg for name, cfg in _read_mcp_file(ws_mcp).items() if name != "desktop"})

    return {k: configs[k] for k in sorted(configs)}

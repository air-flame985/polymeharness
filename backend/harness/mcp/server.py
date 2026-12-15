"""Lightweight standard MCP server framework (JSON-RPC 2.0 over stdio).

Lets standalone capability modules (such as the Windows Desktop Computer Use
server or custom domain modules) expose standard MCP tools with zero third-party
SDK requirement, while remaining 100% compatible with external MCP hosts (Claude
Desktop, Cursor, VS Code, or Polyme Harness itself).
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import inspect
import json
import sys
from typing import Any, Callable

from harness.mcp.protocol import MCP_PROTOCOL_VERSION


def text_content(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def image_content(png_or_image_bytes: bytes, mime_type: str = "image/png") -> dict[str, Any]:
    return {
        "type": "image",
        "data": base64.b64encode(png_or_image_bytes).decode("ascii"),
        "mimeType": mime_type,
    }


@dataclass(frozen=True)
class RegisteredTool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[..., Any]
    annotations: dict[str, Any]

    def to_mcp_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.annotations:
            entry["annotations"] = self.annotations
        return entry


class MCPServer:
    """Minimal, spec-compliant JSON-RPC 2.0 MCP server."""

    def __init__(self, name: str, version: str = "1.0.0"):
        self.name = name
        self.version = version
        self._tools: dict[str, RegisteredTool] = {}
        self._on_close: list[Callable[[], None]] = []

    def on_close(self, fn: Callable[[], None]) -> Callable[[], None]:
        self._on_close.append(fn)
        return fn

    def add_tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[..., Any],
        *,
        annotations: dict[str, Any] | None = None,
    ) -> None:
        self._tools[name] = RegisteredTool(
            name=name,
            description=description,
            input_schema=input_schema,
            handler=handler,
            annotations=annotations or {},
        )

    def tool(
        self,
        name: str = "",
        *,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
        annotations: dict[str, Any] | None = None,
    ):
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            tool_name = name or fn.__name__
            tool_desc = description or (inspect.getdoc(fn) or "").strip()
            schema = input_schema or {"type": "object", "properties": {}, "additionalProperties": False}
            self.add_tool(tool_name, tool_desc, schema, fn, annotations=annotations)
            return fn

        return decorator

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification. Returns None for notifications."""
        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") or {}

        if req_id is None:
            # Notification (e.g. notifications/initialized, notifications/cancelled)
            return None

        try:
            if method == "initialize":
                result = {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": self.name, "version": self.version},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": [t.to_mcp_dict() for t in self._tools.values()]}
            elif method == "tools/call":
                result = self._call_tool(params)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if name not in self._tools:
            return {
                "content": [text_content(f"未知的 MCP 工具：{name}")],
                "isError": True,
            }
        tool = self._tools[name]
        try:
            if not isinstance(arguments, dict):
                raise ValueError("arguments 必须是对象")
            output = tool.handler(**arguments)
            return _normalize_tool_output(output)
        except Exception as exc:
            msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
            return {
                "content": [text_content(f"错误：{msg}")],
                "isError": True,
            }

    def close(self) -> None:
        for fn in self._on_close:
            try:
                fn()
            except Exception:
                pass

    def run_stdio(self) -> None:
        """Serve newline-delimited JSON-RPC 2.0 over stdin/stdout (UTF-8)."""
        stdin = sys.stdin.buffer
        stdout = sys.stdout.buffer
        try:
            for raw_line in iter(stdin.readline, b""):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    reply = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                    stdout.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                    stdout.flush()
                    continue
                if not isinstance(message, dict):
                    continue
                reply = self.handle_message(message)
                if reply is not None:
                    stdout.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                    stdout.flush()
        finally:
            self.close()


def _normalize_tool_output(output: Any) -> dict[str, Any]:
    if isinstance(output, dict) and "content" in output and isinstance(output["content"], list):
        return {"content": output["content"], "isError": bool(output.get("isError", False))}
    if isinstance(output, list):
        return {"content": output, "isError": False}
    if isinstance(output, dict):
        return {"content": [text_content(json.dumps(output, ensure_ascii=False))], "isError": False}
    return {"content": [text_content(str(output))], "isError": False}

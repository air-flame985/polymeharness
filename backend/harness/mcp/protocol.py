"""Model Context Protocol (MCP) wire models and result translation."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any

from harness.attachments import BinaryContent
from harness.tools.base import PERMISSION_EXEC, PERMISSION_READ, PERMISSION_WRITE, ToolAnnotations, ToolResult

MCP_PROTOCOL_VERSION = "2024-11-05"


@dataclass(frozen=True)
class MCPServerConfig:
    """Configuration for one stdio or HTTP MCP server (compatible with `mcpServers` JSON)."""

    name: str
    transport: str = "stdio"                     # "stdio" or "http"
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    timeout_seconds: float = 30.0
    disabled: bool = False
    namespace: bool = True                       # prefix tools as `<server>__<tool>` unless already prefixed
    default_permission: str = PERMISSION_WRITE   # fallback when readOnlyHint is not set
    builtin: bool = False                        # True only for the bundled desktop MCP server

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "MCPServerConfig":
        transport = str(raw.get("transport") or ("http" if raw.get("url") else "stdio")).lower()
        perm = str(raw.get("default_permission") or PERMISSION_WRITE)
        if perm not in (PERMISSION_READ, PERMISSION_WRITE, PERMISSION_EXEC):
            perm = PERMISSION_WRITE
        return cls(
            name=name,
            transport=transport,
            command=str(raw.get("command") or ""),
            args=tuple(str(x) for x in (raw.get("args") or ())),
            env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
            cwd=str(raw.get("cwd") or ""),
            url=str(raw.get("url") or ""),
            headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
            timeout_seconds=float(raw.get("timeout_seconds") or raw.get("timeout") or 30.0),
            disabled=bool(raw.get("disabled", False)),
            namespace=bool(raw.get("namespace", True)),
            default_permission=perm,
        )


def exposed_tool_name(server_name: str, raw_name: str, *, namespace: bool = True) -> str:
    """Map an MCP server's tool name into a collision-free model-facing function name."""
    clean_server = "".join(c if c.isalnum() or c == "_" else "_" for c in server_name).strip("_")
    if not namespace or not clean_server:
        return raw_name
    if raw_name.startswith(f"{clean_server}_") or raw_name.startswith(f"{clean_server}__"):
        return raw_name
    return f"{clean_server}__{raw_name}"


def parse_annotations(raw: dict[str, Any] | None, default_permission: str = PERMISSION_WRITE) -> tuple[ToolAnnotations, str]:
    """Translate MCP `annotations` into `ToolAnnotations` and Harness permission class."""
    data = raw if isinstance(raw, dict) else {}
    read_only = bool(data.get("readOnlyHint", data.get("read_only", False)))
    destructive = bool(data.get("destructiveHint", data.get("destructive", False)))
    idempotent = bool(data.get("idempotentHint", data.get("idempotent", False)))
    open_world = bool(data.get("openWorldHint", data.get("open_world", False)))
    title = str(data.get("title") or "")
    annotations = ToolAnnotations(
        title=title,
        read_only=read_only,
        destructive=destructive,
        idempotent=idempotent,
        open_world=open_world,
    )
    permission = PERMISSION_READ if read_only else default_permission
    return annotations, permission


def translate_call_result(payload: dict[str, Any], *, tool_label: str = "") -> ToolResult:
    """Convert an MCP `tools/call` response dict into a Harness `ToolResult`."""
    is_error = bool(payload.get("isError", False))
    blocks = payload.get("content")
    if not isinstance(blocks, list):
        text = json.dumps(payload, ensure_ascii=False)
        return ToolResult(text, is_error=is_error)

    texts: list[str] = []
    images: list[BinaryContent] = []

    for block in blocks:
        if not isinstance(block, dict):
            texts.append(str(block))
            continue
        kind = block.get("type")
        if kind == "text":
            texts.append(str(block.get("text") or ""))
        elif kind == "image":
            b64 = block.get("data")
            mime = str(block.get("mimeType") or "image/png")
            if isinstance(b64, str) and b64:
                try:
                    raw_bytes = base64.b64decode(b64)
                    images.append(BinaryContent(data=raw_bytes, media_type=mime))
                except (ValueError, TypeError):
                    texts.append(f"[收到无法解码的 MCP 图片块 ({mime})]")
        elif kind == "resource":
            res = block.get("resource") or {}
            uri = res.get("uri", "")
            if "text" in res:
                header = f"[Resource: {uri}]\n" if uri else ""
                texts.append(header + str(res["text"]))
            elif "blob" in res and str(res.get("mimeType") or "").startswith("image/"):
                try:
                    raw_bytes = base64.b64decode(res["blob"])
                    images.append(BinaryContent(data=raw_bytes, media_type=str(res["mimeType"])))
                except (ValueError, TypeError):
                    texts.append(f"[Resource Binary: {uri}]")
            else:
                texts.append(f"[Resource: {uri}]")
        else:
            texts.append(json.dumps(block, ensure_ascii=False))

    if not texts and images:
        texts.append(f"[{tool_label or 'MCP'} 返回了 {len(images)} 张图像观察]")

    return ToolResult(
        content="\n".join(t for t in texts if t) or ("执行失败" if is_error else "已完成"),
        is_error=is_error,
        images=tuple(images),
    )

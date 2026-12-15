"""Event-loop-agnostic MCP clients for stdio and Streamable HTTP transports."""
from __future__ import annotations

import asyncio
from collections import deque
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
import json
import logging
import os
import subprocess
from threading import Lock, RLock, Thread
from typing import Any

import httpx

from core.errors import AppError, UpstreamError, ValidationError
from harness.mcp.protocol import MCP_PROTOCOL_VERSION, MCPServerConfig

logger = logging.getLogger(__name__)


class MCPError(UpstreamError):
    """Raised when an MCP server returns a protocol or transport error."""


class StdioMCPClient:
    """Thread-safe JSON-RPC 2.0 MCP client over subprocess stdio pipes."""

    def __init__(self, config: MCPServerConfig):
        if not config.command:
            raise ValidationError(f"MCP 服务 {config.name!r} 缺少启动命令 command")
        self.config = config
        self._lock = RLock()
        self._pending_lock = Lock()
        self._write_lock = Lock()
        self._proc: subprocess.Popen | None = None
        self._pending: dict[int, Future] = {}
        self._next_id = 0
        self._initialized = False
        self._stderr_tail: deque[str] = deque(maxlen=25)
        self.server_info: dict[str, Any] = {}

    def _ensure_started(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None and self._initialized:
                return
            self._close_locked()
            env = {**os.environ, **self.config.env}
            cwd = self.config.cwd or None
            try:
                proc = subprocess.Popen(
                    [self.config.command, *self.config.args],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=env,
                    bufsize=0,
                )
            except OSError as exc:
                raise MCPError(f"无法启动 MCP 服务 {self.config.name}（{exc}）") from exc

            self._proc = proc
            self._stderr_tail.clear()
            Thread(target=self._read_stdout, args=(proc,), daemon=True, name=f"mcp-out-{self.config.name}").start()
            Thread(target=self._read_stderr, args=(proc,), daemon=True, name=f"mcp-err-{self.config.name}").start()

            init_result = self._request_raw(
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "polymeharness", "version": "2.0.0"},
                },
                timeout=self.config.timeout_seconds,
            )
            self.server_info = init_result.get("serverInfo") or {}
            self._notify_raw("notifications/initialized", {})
            self._initialized = True

    def _read_stdout(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        try:
            for raw_line in iter(proc.stdout.readline, b""):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict) or "id" not in msg:
                    continue
                req_id = msg.get("id")
                with self._pending_lock:
                    fut = self._pending.pop(req_id, None)
                if fut is None or fut.done():
                    continue
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    fut.set_exception(MCPError(f"MCP 服务 {self.config.name} 报错：{detail}"))
                else:
                    fut.set_result(msg.get("result") or {})
        finally:
            stderr_note = self._format_stderr()
            exc = MCPError(f"MCP 服务 {self.config.name} 连接已断开{stderr_note}")
            with self._pending_lock:
                if self._proc is proc or self._proc is None:
                    pending = list(self._pending.values())
                    self._pending.clear()
                else:
                    pending = []
            for fut in pending:
                if not fut.done():
                    fut.set_exception(exc)

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        assert proc.stderr is not None
        try:
            for raw_line in iter(proc.stderr.readline, b""):
                text = raw_line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_tail.append(text)
        except OSError:
            pass

    def _format_stderr(self) -> str:
        if not self._stderr_tail:
            return ""
        tail = " | ".join(list(self._stderr_tail)[-3:])
        return f"（{tail[:240]}）"

    def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise MCPError(f"MCP 服务 {self.config.name} 未运行{self._format_stderr()}")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except OSError as exc:
                raise MCPError(f"向 MCP 服务 {self.config.name} 发送请求失败：{exc}") from exc

    def _notify_raw(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send_json(msg)

    def _request_raw(self, method: str, params: dict[str, Any] | None = None, *, timeout: float) -> dict[str, Any]:
        fut: Future = Future()
        with self._pending_lock:
            self._next_id += 1
            req_id = self._next_id
            self._pending[req_id] = fut
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send_json(msg)
            result = fut.result(timeout=timeout)
            return result if isinstance(result, dict) else {}
        except FutureTimeoutError as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            with self._lock:
                self._close_locked()
            raise MCPError(f"MCP 服务 {self.config.name} 调用 {method} 超时（>{timeout}s），已重启连接") from exc
        except Exception:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise

    def request_sync(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        self._ensure_started()
        return self._request_raw(method, params, timeout=timeout or self.config.timeout_seconds)

    def list_tools_sync(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(20):
            params = {"cursor": cursor} if cursor else {}
            res = self.request_sync("tools/list", params)
            batch = res.get("tools")
            if isinstance(batch, list):
                tools.extend(t for t in batch if isinstance(t, dict))
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool_sync(self, name: str, arguments: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return self.request_sync("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)

    async def call_tool(self, name: str, arguments: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(self.call_tool_sync, name, arguments, timeout=timeout)

    def _close_locked(self) -> None:
        self._initialized = False
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()


class HttpMCPClient:
    """Streamable HTTP JSON-RPC 2.0 MCP client supporting JSON and SSE replies."""

    def __init__(self, config: MCPServerConfig):
        if not config.url:
            raise ValidationError(f"HTTP MCP 服务 {config.name!r} 缺少 url")
        self.config = config
        self._lock = Lock()
        self._next_id = 0
        self._initialized = False
        self._session_id: str = ""
        self.server_info: dict[str, Any] = {}

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **self.config.headers,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _post(self, payload: dict[str, Any], *, timeout: float, expect_reply: bool = True) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(self.config.url, headers=self._headers(), json=payload)
                resp.raise_for_status()
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._session_id = sid
                if not expect_reply or resp.status_code == 202 or not resp.content:
                    return {}
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/event-stream" in ctype:
                    msg = _parse_sse_jsonrpc(resp.text, payload.get("id"))
                else:
                    msg = resp.json()
        except AppError:
            raise
        except Exception as exc:
            raise MCPError(f"HTTP MCP 服务 {self.config.name} 请求失败：{exc}") from exc

        if not isinstance(msg, dict):
            raise MCPError(f"HTTP MCP 服务 {self.config.name} 返回格式非法")
        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise MCPError(f"HTTP MCP 服务 {self.config.name} 报错：{detail}")
        result = msg.get("result")
        return result if isinstance(result, dict) else {}

    def _ensure_initialized(self) -> None:
        with self._lock:
            if self._initialized:
                return
            self._next_id += 1
            res = self._post(
                {
                    "jsonrpc": "2.0",
                    "id": self._next_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "polymeharness", "version": "2.0.0"},
                    },
                },
                timeout=self.config.timeout_seconds,
            )
            self.server_info = res.get("serverInfo") or {}
            self._post(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                timeout=self.config.timeout_seconds,
                expect_reply=False,
            )
            self._initialized = True

    def request_sync(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        self._ensure_initialized()
        with self._lock:
            self._next_id += 1
            req_id = self._next_id
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        return self._post(msg, timeout=timeout or self.config.timeout_seconds)

    def list_tools_sync(self) -> list[dict[str, Any]]:
        res = self.request_sync("tools/list", {})
        tools = res.get("tools")
        return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    def call_tool_sync(self, name: str, arguments: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return self.request_sync("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)

    async def call_tool(self, name: str, arguments: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(self.call_tool_sync, name, arguments, timeout=timeout)

    def close(self) -> None:
        self._initialized = False
        self._session_id = ""


def _parse_sse_jsonrpc(body: str, target_id: Any) -> dict[str, Any]:
    last_msg: dict[str, Any] = {}
    for line in body.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        raw = line[5:].lstrip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            last_msg = parsed
            if target_id is not None and parsed.get("id") == target_id:
                return parsed
    return last_msg


def build_mcp_client(config: MCPServerConfig) -> StdioMCPClient | HttpMCPClient:
    if config.transport == "http":
        return HttpMCPClient(config)
    return StdioMCPClient(config)

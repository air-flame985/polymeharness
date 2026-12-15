"""Desktop Computer Use policy & lifecycle guard.

All `mcp:desktop`-specific knowledge — snapshot version tracking, diff replay,
sensitive control/shortcut detection, protected-field enforcement, takeover
fast-path, approval terminal scoping, and unknown-delivery turn halting — lives
here rather than in the core tool lifecycle or generic MCP provider.
"""
from __future__ import annotations

from dataclasses import replace
import json
from typing import Any

from core.errors import AppError
from harness import events as ev
from harness.events import SessionEvent
from harness.tools.base import ToolContext, ToolResult, ToolSpec
from harness.tools.registry import parse_arguments

_SENSITIVE_CONTROL_WORDS = (
    "删除", "保存", "覆盖", "上传", "提交", "发布", "发送", "关闭", "导出", "退出", "卸载", "支付", "购买",
    "密码", "口令", "验证码", "受保护字段", "授权", "确认支付",
    "delete", "save", "overwrite", "upload", "submit", "publish", "send", "close", "export", "uninstall", "purchase",
    "password", "passcode", "otp", "secret", "token",
)

_READONLY_DESKTOP_TOOLS = frozenset({"desktop_snapshot", "desktop_list_windows"})
_INTERACTION_RANK = {"observe": 0, "assist": 1, "takeover": 2}


def _norm_app(value: Any) -> str:
    return str(value or "").strip().casefold().removesuffix(".exe")


def _norm_hwnd(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, int) and not isinstance(value, bool):
        return hex(value)
    text = str(value).strip()
    try:
        return hex(int(text, 0))
    except ValueError:
        return text.casefold()


def is_sensitive_desktop_action(name: str, args: dict[str, Any], control_labels: list[str]) -> bool:
    """Flag shortcuts, protected inputs, or controls that could destroy data or leak credentials."""
    steps = args.get("steps") if name == "desktop_run_steps" and isinstance(args.get("steps"), list) else [args]
    for step in steps:
        if not isinstance(step, dict):
            continue
        keys = [str(k).upper() for k in (step.get("keys") or ())]
        if keys:
            key_set = set(keys)
            if "ALT" in key_set and "F4" in key_set:
                return True
            if ("CTRL" in key_set or "CONTROL" in key_set) and key_set.intersection({"S", "W", "Q", "P"}):
                return True
            if "DELETE" in key_set or "DEL" in key_set:
                return True
    for raw_label in control_labels:
        label = str(raw_label or "").casefold()
        if label and any(word in label for word in _SENSITIVE_CONTROL_WORDS):
            return True
    return False


def _parse_desktop_payloads(content: str) -> list[dict[str, Any]]:
    text = (content or "").strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
        return [obj] if isinstance(obj, dict) else []
    except (ValueError, TypeError):
        pass
    payloads: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            payloads.append(obj)
    return payloads


def _latest_desktop_snapshot_id(log: list[SessionEvent]) -> str | None:
    """Return latest active desktop snapshot_id in this turn, '' if invalidated, or None if unseen."""
    for event in reversed(log):
        if event.type == ev.TURN_START:
            break
        if event.type != ev.TOOL_RESULT:
            continue
        name = event.data.get("name", "")
        if not name.startswith("desktop_"):
            continue
        if event.data.get("is_error"):
            if "unknown:" in str(event.data.get("content", "")):
                return ""
            continue
        if name == "desktop_focus_window":
            return ""
        for payload in reversed(_parse_desktop_payloads(event.data.get("content", ""))):
            sid = payload.get("snapshot_id")
            if isinstance(sid, str) and sid:
                return sid
    return None


def _desktop_view_for(log: list[SessionEvent], version: str | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Resolve (window, controls) context matching a given snapshot_id in this turn."""
    if not version:
        return None, {}
    matched = False
    window: dict[str, Any] | None = None
    image_size = None
    controls: dict[str, Any] = {}
    diffs: list[dict[str, Any]] = []
    for event in reversed(log):
        if event.type == ev.TURN_START:
            break
        if event.type != ev.TOOL_RESULT or event.data.get("is_error"):
            continue
        name = event.data.get("name", "")
        if not name.startswith("desktop_"):
            continue
        if name == "desktop_focus_window":
            break
        for payload in reversed(_parse_desktop_payloads(event.data.get("content", ""))):
            if not matched:
                if payload.get("snapshot_id") != version:
                    continue
                matched = True
            if window is None and isinstance(payload.get("window"), dict):
                window = payload["window"]
            if image_size is None and payload.get("image_size") is not None:
                image_size = payload["image_size"]
            if isinstance(payload.get("controls"), dict):
                controls = dict(payload["controls"])
                for diff in reversed(diffs):
                    for ref in diff.get("removed", ()):
                        controls.pop(ref, None)
                    for ref, entry in (diff.get("added") or {}).items():
                        controls[ref] = dict(entry)
                    for ref, delta in (diff.get("changed") or {}).items():
                        if ref in controls and isinstance(delta, dict):
                            controls[ref] = {**controls[ref], **delta}
                if window is not None:
                    return {**window, "_image_size": image_size}, controls
            elif isinstance(payload.get("diff"), dict):
                diffs.append(payload["diff"])
        if matched and window is not None and controls:
            return {**window, "_image_size": image_size}, controls
    if matched and window is not None:
        return {**window, "_image_size": image_size}, controls
    return None, controls


def _desktop_target_for(log: list[SessionEvent], arguments: dict[str, Any]) -> dict[str, Any] | None:
    window, controls = _desktop_view_for(log, arguments.get("snapshot_id"))
    if not window:
        return None
    control = controls.get(arguments.get("ref"), {}) if arguments.get("ref") else {}
    return {
        "program": window.get("program"),
        "title": window.get("title"),
        "hwnd": window.get("hwnd"),
        "control": control.get("name"),
        "image_size": window.get("_image_size"),
    }


def _desktop_control_labels(log: list[SessionEvent], name: str, arguments: dict[str, Any]) -> list[str]:
    _, controls = _desktop_view_for(log, arguments.get("snapshot_id"))
    if not controls:
        return []
    steps = arguments.get("steps") if name == "desktop_run_steps" and isinstance(arguments.get("steps"), list) else [arguments]
    labels: list[str] = []
    for step in steps:
        if isinstance(step, dict) and step.get("ref"):
            entry = controls.get(step["ref"])
            if isinstance(entry, dict) and entry.get("name"):
                labels.append(str(entry["name"]))
    return labels


def _latest_granted_focus_in_turn(log: list[SessionEvent]) -> dict[str, Any] | None:
    """Return the latest approved `desktop_focus_window` grant in this turn (with PID/hwnd if observed)."""
    approved_ids: set[str] = set()
    result_windows: dict[str, dict[str, Any]] = {}
    for event in reversed(log):
        if event.type == ev.TURN_START:
            break
        if (
            event.type == ev.TOOL_RESULT
            and event.data.get("name") == "desktop_focus_window"
            and not event.data.get("is_error")
        ):
            call_id = str(event.data.get("tool_call_id") or "")
            for payload in reversed(_parse_desktop_payloads(event.data.get("content", ""))):
                if isinstance(payload.get("window"), dict):
                    result_windows[call_id] = payload["window"]
                    break
        elif (
            event.type == ev.TOOL_APPROVAL_DECISION
            and event.data.get("approved")
            and event.data.get("name") == "desktop_focus_window"
        ):
            approved_ids.add(str(event.data.get("tool_call_id") or ""))
        elif (
            event.type == ev.TOOL_CALL
            and event.data.get("name") == "desktop_focus_window"
            and str(event.data.get("tool_call_id") or "") in approved_ids
        ):
            call_id = str(event.data.get("tool_call_id") or "")
            try:
                focus_args = parse_arguments(event.data.get("arguments", "{}"))
            except AppError:
                continue
            win = result_windows.get(call_id, {})
            return {
                "app": _norm_app(focus_args.get("app")),
                "raw_app": str(focus_args.get("app") or ""),
                "interaction": str(focus_args.get("interaction") or "assist"),
                "pid": win.get("pid"),
                "hwnd": _norm_hwnd(win.get("hwnd") or focus_args.get("hwnd")),
            }
    return None


def _known_window_pid(log: list[SessionEvent], hwnd: str) -> int | None:
    """Look up the observed PID for `hwnd` from recent desktop observations in this turn."""
    target = _norm_hwnd(hwnd)
    if not target:
        return None
    for event in reversed(log):
        if event.type == ev.TURN_START:
            break
        if event.type != ev.TOOL_RESULT or event.data.get("is_error"):
            continue
        if not str(event.data.get("name") or "").startswith("desktop_"):
            continue
        for payload in reversed(_parse_desktop_payloads(event.data.get("content", ""))):
            win = payload.get("window")
            if isinstance(win, dict) and _norm_hwnd(win.get("hwnd")) == target and win.get("pid") is not None:
                return int(win["pid"])
            windows = payload.get("windows")
            if isinstance(windows, list):
                for item in windows:
                    if isinstance(item, dict) and _norm_hwnd(item.get("hwnd")) == target and item.get("pid") is not None:
                        return int(item["pid"])
    return None


def _same_process_refocus(log: list[SessionEvent], args: dict[str, Any]) -> dict[str, Any] | None:
    """Return active grant if `desktop_focus_window` merely refocuses the same approved PID/hwnd."""
    if args.get("launch"):
        return None
    granted = _latest_granted_focus_in_turn(log)
    if granted is None:
        return None
    req_app = _norm_app(args.get("app"))
    req_mode = str(args.get("interaction") or "assist")
    if not req_app or req_app != granted["app"]:
        return None
    if _INTERACTION_RANK.get(req_mode, 99) > _INTERACTION_RANK.get(granted["interaction"], -1):
        return None
    req_hwnd = _norm_hwnd(args.get("hwnd"))
    if not req_hwnd:
        return granted
    if granted["hwnd"] and req_hwnd == granted["hwnd"]:
        return granted
    if granted["pid"] is not None:
        observed_pid = _known_window_pid(log, req_hwnd)
        if observed_pid is not None and observed_pid == int(granted["pid"]):
            return granted
    return None


def _granted_takeover_in_turn(log: list[SessionEvent]) -> dict[str, str] | None:
    """Return approved desktop_focus_window takeover target in this turn, if any."""
    granted = _latest_granted_focus_in_turn(log)
    if granted and granted["interaction"] == "takeover":
        return {"app": granted["raw_app"], "interaction": "takeover"}
    return None


def _has_focus_grant_in_turn(log: list[SessionEvent]) -> bool:
    for event in reversed(log):
        if event.type == ev.TURN_START:
            break
        if (
            event.type == ev.TOOL_RESULT
            and event.data.get("name") == "desktop_focus_window"
            and not event.data.get("is_error")
        ):
            return True
    return False


class DesktopToolGuard:
    """Encapsulates all `mcp:desktop` security & runtime rules behind `ToolGuard`."""

    def matches(self, spec: ToolSpec) -> bool:
        return spec.source == "mcp:desktop"

    def preflight(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        log: list[SessionEvent],
        decision: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if spec.name == "desktop_focus_window":
            if decision is None:
                granted = _same_process_refocus(log, args)
                if granted is not None:
                    return {
                        "allow_audit": {
                            "verdict": "allow",
                            "model_verdict": None,
                            "review_status": "same_app_refocus",
                            "action_facts": {
                                "tool": spec.name,
                                "source": spec.source,
                                "granted_app": granted["raw_app"],
                                "hwnd": str(args.get("hwnd") or ""),
                            },
                            "reason": f"本轮已批准 {granted['raw_app']}（{granted['interaction']}），同进程窗口切换直接放行",
                            "review_model": "",
                            "review_route": "local",
                        }
                    }
            mode = args.get("interaction", "assist")
            return {
                "reason": f"申请本轮应用授权：{args.get('app')} · {mode}（takeover 可占用键鼠）",
                "fields": {},
            }
        if decision is None and spec.name not in _READONLY_DESKTOP_TOOLS:
            provided = args.get("snapshot_id")
            latest_id = _latest_desktop_snapshot_id(log)
            if provided:
                if latest_id is not None and latest_id != provided:
                    raise AppError("快照已过期，请先重新调用 desktop_snapshot 获取最新界面后再操作")
            elif _has_focus_grant_in_turn(log):
                raise AppError("缺少最新 snapshot_id，请先调用 desktop_snapshot 获取当前界面后再操作")
        return None

    def approval_extra(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        log: list[SessionEvent],
    ) -> dict[str, Any]:
        target = _desktop_target_for(log, args)
        return {"desktop_target": target} if target else {}

    def prepare_context(
        self,
        ctx: ToolContext,
        spec: ToolSpec,
        decision: dict[str, Any],
    ) -> ToolContext:
        return replace(ctx, approval_terminal=decision.get("terminal"))

    def fast_allow_audit(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        log: list[SessionEvent],
        user: SessionEvent | None,
        call_seq: int,
        policy_version: str,
        audit: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if user is None or spec.annotations.destructive:
            return None
        desktop_grant = _granted_takeover_in_turn(log)
        if desktop_grant is None:
            return None
        control_labels = _desktop_control_labels(log, spec.name, args)
        if is_sensitive_desktop_action(spec.name, args, control_labels):
            return None
        return {
            "tool_call_seq": call_seq,
            "user_message_seq": user.seq,
            "verdict": "allow",
            "model_verdict": None,
            "review_status": "granted_takeover",
            "action_facts": {"tool": spec.name, "source": spec.source, "granted_app": desktop_grant["app"]},
            "reason": f"本轮已人工批准 takeover 接管 {desktop_grant['app']}，非高危动作直接放行",
            "review_model": "",
            "review_route": "local",
            "policy_version": policy_version,
            **(audit or {}),
        }

    def prepare_call_arguments(
        self,
        remote_name: str,
        kwargs: dict[str, Any],
        ctx: ToolContext,
    ) -> dict[str, Any]:
        if remote_name in _READONLY_DESKTOP_TOOLS:
            return kwargs
        cleaned = dict(kwargs)
        cleaned.pop("_approval_terminal", None)
        if remote_name != "desktop_focus_window" and ctx.approval_terminal:
            cleaned["_approval_terminal"] = ctx.approval_terminal
        return cleaned

    def wrap_call_error(self, remote_name: str, exc: Exception) -> ToolResult:
        msg = getattr(exc, "message", None) or str(exc)
        stops = remote_name not in _READONLY_DESKTOP_TOOLS
        return ToolResult(f"错误：{msg}", is_error=True, stops_turn=stops)

    def wrap_call_result(
        self,
        remote_name: str,
        payload: dict[str, Any],
        result: ToolResult,
    ) -> ToolResult:
        if remote_name in _READONLY_DESKTOP_TOOLS:
            return result
        if result.is_error and "unknown:" in result.content:
            return ToolResult(result.content, is_error=True, stops_turn=True)
        try:
            summary = json.loads(payload["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            summary = {}
        if isinstance(summary, dict) and summary.get("delivery") == "unknown":
            return ToolResult(result.content, is_error=True, stops_turn=True)
        return result

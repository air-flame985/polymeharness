"""Stateful Desktop Computer Use session encapsulated inside the MCP server.

All window focus tracking, UIA element `ref` indexing (`e1`, `e2`, ...), DPI
coordinate translation, TOCTOU stale-ref checks, post-action incremental tree
diffs, and UIA-first -> mouse/keyboard fallback stay strictly internal to this
module. The host agent harness sees only clean MCP tools and standard results.
"""
from __future__ import annotations

from collections import Counter
import json
import time
import uuid
from typing import Any

from core.errors import ConflictError, ValidationError
from harness.mcp.server import image_content, text_content
from mcp_servers.desktop.driver import DELIVERED, InputNotSent, NOT_SENT, STALE, IsolatedWindowsDriver
from mcp_servers.desktop.types import ControlNode, Frame, WindowInfo


def _parse_hwnd(value: str | int | None) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text, 0)
        except ValueError as exc:
            raise ValidationError(f"无效的窗口句柄 {value!r}（示例：'0x12345'）") from exc
    raise ValidationError("hwnd 必须是字符串或整数")


def _compute_diff(before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compute a compact, high-signal delta between two public control maps."""
    added = {ref: entry for ref, entry in after.items() if ref not in before}
    removed = sorted(before.keys() - after.keys())
    changed: dict[str, dict[str, Any]] = {}
    for ref, entry in after.items():
        prev = before.get(ref)
        if prev is None:
            continue
        delta = {
            k: entry.get(k)
            for k in sorted((entry.keys() | prev.keys()) - {"center"})
            if entry.get(k) != prev.get(k)
        }
        if delta:
            changed[ref] = delta
    out: dict[str, Any] = {}
    if added:
        out["added"] = added
    if changed:
        out["changed"] = changed
    if removed:
        out["removed"] = removed
    return out


class UnknownDelivery(ConflictError):
    pass


class DesktopSession:
    """Manages active window binding, snapshot refs, TOCTOU guards, and post-action diffs."""

    def __init__(self, driver: Any = None, *, interaction="assist", require_grant=True):
        self.require_grant = require_grant
        self.granted_process = None
        self.interaction = interaction
        self._driver = driver
        self.active_window: WindowInfo | None = None
        self.nodes: dict[str, dict[str, Any]] = {}
        self.frame: Frame | None = None
        self._frame_png = None
        self._sent = False
        self.snapshot_id = ""
        self.visible = {}
        self._ref_counter: int = 0

    @property
    def driver(self):
        if self._driver is None:
            self._driver = IsolatedWindowsDriver()
        return self._driver

    def close(self) -> None:
        if self._driver is not None and hasattr(self._driver, "close"):
            self._driver.close()

    def _version(self, controls):
        self.visible = controls
        self.snapshot_id = uuid.uuid4().hex
        return self.snapshot_id

    def _send(self, method, *args, **kwargs):
        if self.interaction not in ("assist", "takeover"):
            raise ConflictError("not_sent: 当前只允许观察")
        if method != "semantic_action" and self.interaction != "takeover":
            raise ConflictError("not_sent: 需要用户授权前台接管，未发送键鼠输入")
        try:
            result = getattr(self.driver, method)(*args, **kwargs)
            if method == "semantic_action" and result not in (DELIVERED, STALE, NOT_SENT):
                raise ConflictError("未确认动作是否发送")
            if method != "semantic_action" or result == DELIVERED:
                self._sent = True
            return result
        except InputNotSent as error:
            if self._sent:
                self.frame = None
                self._version({})
                raise UnknownDelivery(f"unknown: 操作部分完成，请核实：{error}") from error
            raise ConflictError(f"not_sent: {error}，未发送输入，请重新观察") from error
        except Exception as error:
            self.nodes = {}
            self.frame = None
            self._version({})
            raise UnknownDelivery(f"unknown: {method} 结果未知，请先核实，禁止重复操作：{error}") from error

    def _check_approved_target(self, terminal, arguments):
        window = self.active_window
        if not window or self._require_active() != window:
            raise InputNotSent("目标窗口已变化")
        self.driver.restore_after_approval(window, terminal)
        if self._require_active() != window or self.driver.foreground_hwnd() != window.hwnd:
            raise InputNotSent("恢复焦点后目标已变化")
        steps = arguments.get("steps", [arguments])
        points = [(step["x"], step["y"]) for step in steps if "x" in step and "y" in step]
        points.extend(step["drag_to"] for step in steps if step.get("drag_to"))
        if not points:
            return
        if not self.frame or not self._frame_png:
            raise InputNotSent("截图已失效")
        frame, png = self.driver.capture(window.hwnd, allow_activation=False)
        if frame != self.frame:
            raise InputNotSent("截图区域已变化")
        from io import BytesIO
        from PIL import Image, ImageChops, ImageStat
        with Image.open(BytesIO(self._frame_png)) as original, Image.open(BytesIO(png)) as current:
            for horizontal, vertical in points:
                frame.to_screen(horizontal, vertical)
                left, top = int(horizontal), int(vertical)
                box = (max(0, left-24), max(0, top-16), min(original.width, left+25), min(original.height, top+17))
                difference = ImageChops.difference(original.crop(box), current.crop(box))
                if max(ImageStat.Stat(difference).mean) > 4:
                    raise InputNotSent("审批期间点击区域已变化")

    def checked_action(self, handler, *, snapshot_id=None, expect_name=None, _approval_terminal=None, **arguments):
        if self.require_grant and not snapshot_id:
            raise ConflictError("请先调用 desktop_snapshot 并传入 snapshot_id")
        if snapshot_id is not None and (not snapshot_id or snapshot_id != self.snapshot_id):
            raise ConflictError("快照已过期，请重新调用 desktop_snapshot")
        self._sent = False
        if _approval_terminal and self.interaction == "takeover":
            try:
                self._check_approved_target(_approval_terminal, arguments)
            except Exception as error:
                raise ConflictError(f"not_sent: {error}，未发送输入，请重新观察") from error
        result = handler(**arguments)
        if isinstance(result, dict):
            result["delivery"] = "delivered"
            if expect_name:
                matched = any(node["name"] == expect_name for node in self.nodes.values())
                result["delivery"] = "verified" if matched else "unknown"
                result["expected_name"] = expect_name
        return result

    def _check_grant(self, window):
        if self.require_grant and self.granted_process != window.process_identity:
            raise ConflictError("未授权此应用，请通过 desktop_focus_window 申请本轮权限")

    def _bind(self, window: WindowInfo) -> WindowInfo:
        self._check_grant(window)
        if self.active_window is None or self.active_window.hwnd != window.hwnd or self.active_window.process_identity != window.process_identity:
            self._version({})
            self.nodes = {}
            self.frame = None
        self.active_window = window
        return window

    @staticmethod
    def _window_area(win: WindowInfo) -> int:
        left, top, right, bottom = win.bounds
        return max(0, right - left) * max(0, bottom - top)

    def _pick_best_window(self, candidates: list[WindowInfo]) -> WindowInfo:
        """Prefer active dialog/foreground window (unless tiny floating bar), else largest main window."""
        fg = self.driver.foreground_hwnd()
        fg_win = next((w for w in candidates if w.hwnd == fg), None)
        if fg_win is not None:
            left, top, right, bottom = fg_win.bounds
            if fg_win.window_class == "#32770" or (right - left >= 260 and bottom - top >= 160):
                return fg_win
        return max(candidates, key=self._window_area)

    def _resolve_target(self, *, hwnd: str | int | None = None, app: str = "") -> WindowInfo:
        parsed_hwnd = _parse_hwnd(hwnd)
        if parsed_hwnd is not None:
            return self._bind(self.driver.identify(parsed_hwnd))
        if app.strip():
            needle = app.strip().casefold()
            matches = [
                win for win in self.driver.list_windows()
                if (not self.require_grant or win.process_identity == self.granted_process)
                and (needle in win.program.casefold() or needle in win.title.casefold())
            ]
            if matches:
                return self._bind(self._pick_best_window(matches))
            raise ValidationError(f"未找到匹配的已打开窗口：{app!r}。可先调用 desktop_focus_window(app=..., launch=true) 启动。")
        if self.active_window is not None:
            # Automatically follow a newly opened same-process modal dialog (e.g. New Document / Color Picker).
            popup = self._detect_same_process_popup(self.active_window)
            if popup is not None:
                return self._bind(popup)
            try:
                return self._bind(self.driver.identify(self.active_window.hwnd))
            except Exception:
                self.active_window = None
        windows = self.driver.list_windows()
        if self.require_grant:
            windows = [item for item in windows if item.process_identity == self.granted_process]
        if not windows:
            raise ValidationError("当前桌面没有可操作的可见窗口")
        return self._bind(self._pick_best_window(windows))

    def list_windows(self) -> dict[str, Any]:
        windows = self.driver.list_windows()
        active_hwnd = self.active_window.hwnd if self.active_window else self.driver.foreground_hwnd()
        return {
            "count": len(windows),
            "windows": [w.to_summary(active=(w.hwnd == active_hwnd)) for w in windows],
        }

    def focus_window(
        self,
        *,
        hwnd: str | int | None = None,
        app: str = "",
        launch: bool = False,
        interaction: str = "assist",
    ) -> dict[str, Any]:
        if interaction not in ("observe", "assist", "takeover"):
            raise ValidationError("未知桌面交互模式")
        if not app.strip():
            raise ValidationError("需提供目标应用的准确程序名")
        if launch and interaction != "takeover":
            raise ConflictError("启动应用需要 takeover 授权")
        target = _parse_hwnd(hwnd)
        name = app.strip().casefold().removesuffix(".exe")
        candidates = [item for item in self.driver.list_windows()
                      if item.program.casefold().removesuffix(".exe") == name
                      and (target is None or target == item.hwnd)]
        if len(candidates) > 1:
            if len({item.process_identity for item in candidates}) > 1:
                raise ValidationError("有多个候选窗口，请同时指定 hwnd")
            candidates = [self._pick_best_window(candidates)]
        self.granted_process = None
        self.active_window = None
        self.nodes = {}
        self.frame = None
        self._version({})
        self.interaction = interaction
        if not candidates:
            if not launch or target is not None:
                raise ValidationError("未找到指定程序，请核对 desktop_list_windows")
            window = self.driver.launch_app(app.strip())
            self.granted_process = window.process_identity
            return self._await_ready(window)
        window = self.driver.identify(candidates[0].hwnd)
        if window.process_identity != candidates[0].process_identity:
            raise ConflictError("应用身份已变更")
        self.granted_process = window.process_identity
        if interaction == "takeover":
            window = self.driver.activate(window.hwnd)
        self._bind(window)
        return {"status": "focused" if interaction == "takeover" else "bound",
                "interaction": interaction, "window": window.to_summary()}

    def _await_ready(self, initial):
        window = self._bind(initial)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            time.sleep(0.15)
            candidates = [item for item in self.driver.list_windows()
                          if item.process_identity == initial.process_identity]
            if not candidates:
                continue
            current = self._pick_best_window(candidates)
            stable = current.hwnd == window.hwnd and current.bounds == window.bounds
            window = self._bind(current)
            if stable:
                try:
                    if self.driver.tree(window.hwnd).nodes:
                        return {"status": "launched", "ready": True, "window": window.to_summary(active=True)}
                except (ConflictError, ValidationError, OSError):
                    continue
        candidates = [item for item in self.driver.list_windows()
                      if item.process_identity == initial.process_identity]
        if candidates:
            window = self._bind(self._pick_best_window(candidates))
        return {"status": "initializing", "ready": False, "window": window.to_summary(), "next": "desktop_snapshot"}

    def _public_controls(
        self,
        nodes: dict[str, dict[str, Any]],
        *,
        roles: list[str] | None = None,
        name_contains: str = "",
        actionable_only: bool = False,
        max_nodes: int = 120,
    ) -> dict[str, dict[str, Any]]:
        public: dict[str, dict[str, Any]] = {}
        needle = name_contains.strip().casefold()
        role_set = set(roles or ())
        limit = max(1, min(300, max_nodes))
        for ref, node in nodes.items():
            if role_set and node["role"] not in role_set:
                continue
            if actionable_only and not node["actions"] and not node["name"]:
                continue
            if needle and needle not in node["name"].casefold() and needle not in str(node.get("value") or "").casefold():
                continue
            entry: dict[str, Any] = {"role": node["role"], "name": node["name"]}
            if node["actions"]:
                entry["actions"] = node["actions"]
            if node["value"] is not None:
                entry["value"] = node["value"]
            if node["state"]:
                entry.update(node["state"])
            if self.frame is not None:
                center = self.frame.to_image_center(node["bounds"])
                if center is not None:
                    entry["center"] = center
            public[ref] = entry
            if len(public) >= limit:
                break
        return public

    def snapshot(
        self,
        *,
        hwnd: str | int | None = None,
        app: str = "",
        mode: str = "tree",
        roles: list[str] | None = None,
        name_contains: str = "",
        actionable_only: bool = False,
        max_nodes: int = 120,
    ) -> list[dict[str, Any]]:
        if mode not in ("auto", "hybrid", "tree", "screenshot"):
            raise ValidationError("mode 必须是 hybrid、tree 或 screenshot")
        if self.require_grant and self.granted_process is None:
            raise ConflictError("请先通过 desktop_focus_window 申请本轮应用权限")
        window = self._resolve_target(hwnd=hwnd, app=app)
        content_blocks: list[dict[str, Any]] = []

        self.frame = None
        png_bytes = None
        warnings = {}
        tree = None
        if mode != "screenshot":
            try:
                tree = self.driver.tree(window.hwnd)
            except (OSError, ConflictError, ValidationError) as error:
                if mode == "tree":
                    raise
                warnings["tree"] = str(error)
        if mode in ("screenshot", "hybrid") or (mode == "auto" and not (tree and any(node.actions and not node.protected for node in tree.nodes))):
            try:
                self.frame, png_bytes = self.driver.capture(window.hwnd, allow_activation=self.interaction == "takeover")
            except (OSError, ConflictError, ValidationError) as error:
                if tree is None or not tree.nodes:
                    raise
                warnings["capture"] = str(error)
        current = self.driver.identify(window.hwnd)
        if current.process_identity != window.process_identity or current.bounds != window.bounds:
            self.frame = None
            self.nodes = {}
            raise ConflictError("观察期间窗口变化，请重新观察")
        self._frame_png = png_bytes
        self.nodes = self._index_controls(tree.nodes) if tree else {}
        if tree:
            public_controls = self._public_controls(
                self.nodes,
                roles=roles,
                name_contains=name_contains,
                actionable_only=actionable_only,
                max_nodes=max_nodes,
            )

        payload: dict[str, Any] = {
            "window": window.to_summary(active=True),
            "mode": mode,
            "snapshot_id": self._version(public_controls if tree else {}),
        }
        if self.frame is not None:
            payload["image_size"] = list(self.frame.image_size)
        if warnings:
            payload.update(status="partial", warnings=warnings)
        if tree:
            payload["tree_complete"] = tree.complete
            payload["control_count"] = len(public_controls)
            payload["controls"] = public_controls
            actionable_count = sum(1 for c in public_controls.values() if c.get("actions"))
            if mode in ("auto", "tree") and png_bytes is None and actionable_count < 3:
                payload["hint"] = (
                    "当前窗口可交互 UIA 控件较少，可能是画布、网页或自绘界面；"
                    "如需视觉定位，请调用 desktop_snapshot(mode='screenshot') 或 mode='hybrid'。"
                )

        content_blocks.append(text_content(json.dumps(payload, ensure_ascii=False)))
        if png_bytes is not None:
            content_blocks.append(image_content(png_bytes, "image/png"))
        return content_blocks

    def _index_controls(self, nodes: list[ControlNode]) -> dict[str, dict[str, Any]]:
        counts = Counter(n.identity for n in nodes if n.identity)
        prior_by_id = {
            data["identity"]: ref
            for ref, data in self.nodes.items()
            if data.get("identity") and data.get("stable")
        }
        prior_by_fallback = {
            data["fallback_key"]: ref
            for ref, data in self.nodes.items()
            if data.get("fallback_key")
        }
        fallback_seen: Counter = Counter()
        indexed: dict[str, dict[str, Any]] = {}
        for node in nodes:
            stable = bool(node.identity) and counts[node.identity] == 1 and not node.protected
            fallback_key = None
            if stable:
                ref = prior_by_id.get(node.identity)
            else:
                base_key = (node.role, tuple(node.bounds), bool(node.protected))
                occ = fallback_seen[base_key]
                fallback_seen[base_key] += 1
                fallback_key = (*base_key, occ)
                ref = prior_by_fallback.get(fallback_key)
            if not ref:
                self._ref_counter += 1
                ref = f"e{self._ref_counter}"
            indexed[ref] = {
                "identity": "" if node.protected else node.identity,
                "fallback_key": fallback_key,
                "role": node.role,
                "name": "[受保护字段]" if node.protected else node.name,
                "bounds": list(node.bounds),
                "actions": list(node.actions) if stable else [],
                "value": None if node.protected else node.value,
                "state": {} if node.protected else (node.state or {}),
                "stable": stable,
            }
        return indexed

    def _require_active(self) -> WindowInfo:
        if self.active_window is None:
            return self._resolve_target()
        current = self.driver.identify(self.active_window.hwnd)
        self._check_grant(current)
        if current.process_identity != self.active_window.process_identity:
            raise ConflictError("窗口身份发生变化，请重新观察")
        if current.bounds != self.active_window.bounds:
            self.frame = None
        return current

    def _detect_same_process_popup(self, original: WindowInfo) -> WindowInfo | None:
        """Detect if an action opened a new visible dialog/window belonging to the same process."""
        try:
            fg = self.driver.foreground_hwnd()
        except Exception:
            return None
        if not fg or fg == original.hwnd:
            return None
        try:
            candidate = self.driver.identify(fg)
        except Exception:
            return None
        if candidate.process_identity == original.process_identity:
            return candidate
        return None

    def _observe_delta(self, before_window: WindowInfo, before_public: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Refresh UIA tree after an action and return compact diff (or full view on window change)."""
        base = self.snapshot_id
        self.frame = None
        result = self._refresh_after_action(before_window, self.visible if base else before_public)
        controls = self._public_controls(self.nodes)
        return {**result, "base_snapshot_id": base, "snapshot_id": self._version(controls)}

    def _refresh_after_action(self, before_window, before_public):
        deadline = time.monotonic() + 0.35
        popup = self._detect_same_process_popup(before_window)
        prior_ids = {item["identity"] for item in self.nodes.values()}
        while not popup:
            try:
                current = self.driver.identify(before_window.hwnd)
                if current.process_identity != before_window.process_identity:
                    raise ConflictError("目标已变化")
                tree = self.driver.tree(current.hwnd)
                updated = self._index_controls(tree.nodes)
                diff = _compute_diff(before_public, self._public_controls(updated))
                if time.monotonic() >= deadline or (diff and not any(
                    node.role == "Window" and node.identity not in prior_ids for node in tree.nodes
                )):
                    break
            except Exception:
                time.sleep(0.05)
                popup = self._detect_same_process_popup(before_window)
                if not popup:
                    self.nodes = {}
                    return {"changed": None, "observation": "unavailable"}
                break
            time.sleep(0.05)
            popup = self._detect_same_process_popup(before_window)
        if popup is not None:
            self._bind(popup)
            try:
                tree = self.driver.tree(popup.hwnd)
                self.nodes = self._index_controls(tree.nodes)
                controls = self._public_controls(self.nodes)
            except Exception:
                controls = {}
            return {
                "changed": True,
                "window_changed": True,
                "window": popup.to_summary(active=True),
                "controls": controls,
            }

        self.active_window = current
        self.nodes = updated
        after_public = self._public_controls(self.nodes)
        diff = _compute_diff(before_public, after_public)
        if not diff:
            return {"changed": False}

        # If the diff is smaller than a full dump, return the compact delta; otherwise return full controls.
        if len(json.dumps(diff, ensure_ascii=False)) <= len(json.dumps(after_public, ensure_ascii=False)):
            return {"changed": True, "diff": diff}
        return {"changed": True, "controls": after_public}

    def _resolve_live_ref(self, window: WindowInfo, ref: str) -> dict[str, Any]:
        """Verify `ref` still exists in the live UIA tree before issuing coordinate fallback (TOCTOU guard)."""
        cached = self.nodes.get(ref)
        if cached is None:
            raise ConflictError(f"未找到控件引用 {ref!r}，请先调用 desktop_snapshot")
        identity = cached.get("identity")
        if identity:
            tree = self.driver.tree(window.hwnd)
            self.nodes = self._index_controls(tree.nodes)
            live = self.nodes.get(ref)
            if live is None or live.get("identity") != identity:
                raise ConflictError(f"控件 {ref!r}（{cached['name']}）已消失或状态已变化，已中止点击以防误操作，请重新观察")
            return live
        return cached

    def _screen_point_from_ref_or_xy(
        self,
        *,
        window: WindowInfo,
        ref: str | None = None,
        x: float | None = None,
        y: float | None = None,
        verify_live: bool = True,
    ) -> tuple[int, int, dict[str, Any] | None]:
        if ref:
            node = self._resolve_live_ref(window, ref) if verify_live else self.nodes.get(ref)
            if node is None:
                raise ConflictError(f"未找到控件引用 {ref!r}，请先重新调用 desktop_snapshot")
            left, top, right, bottom = node["bounds"]
            if right <= left or bottom <= top:
                raise ValidationError(f"控件 {ref!r} 没有有效的屏幕矩形区域")
            return ((left + right) // 2, (top + bottom) // 2, node)
        if x is not None and y is not None:
            if self.frame is None:
                raise ConflictError("使用截图坐标 (x, y) 前，请先调用 desktop_snapshot(mode='hybrid' 或 'screenshot')")
            sx, sy = self.frame.to_screen(x, y)
            return (sx, sy, None)
        raise ValidationError("必须提供控件引用 ref（如 'e3'）或截图坐标 x, y")

    def click(
        self,
        *,
        ref: str | None = None,
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        clicks: int = 1,
        drag_to: list[float] | None = None,
        _observe: bool = True,
    ) -> dict[str, Any]:
        if button not in ("left", "right", "middle"):
            raise ValidationError("button 必须是 left、right 或 middle")
        if clicks not in (1, 2, 3):
            raise ValidationError("clicks 必须是 1、2 或 3")
        window = self._require_active()
        before_public = self._public_controls(self.nodes) if _observe else {}

        # 1. Semantic UIA fast-path when clicking a known ref with single left click
        if ref and button == "left" and clicks == 1 and drag_to is None:
            node = self.nodes.get(ref)
            if node is None:
                raise ConflictError(f"未找到控件引用 {ref!r}，请先调用 desktop_snapshot")
            if node.get("identity") and any(a in node["actions"] for a in ("click", "select", "toggle", "expand")):
                res = self._send("semantic_action", window.hwnd, node["identity"], "click")
                if res == STALE:
                    raise ConflictError(f"控件 {ref!r}（{node['name']}）已消失或状态已变化，已中止点击，请重新观察")
                if res == DELIVERED:
                    time.sleep(0.12)
                    reply = {
                        "status": "ok",
                        "channel": "uia",
                        "target": {"ref": ref, "role": node["role"], "name": node["name"]},
                    }
                    if _observe:
                        reply.update(self._observe_delta(window, before_public))
                    return reply

        # 2. TOCTOU-checked coordinate fallback (verifies live control identity & fresh bounds for refs)
        sx, sy, node = self._screen_point_from_ref_or_xy(window=window, ref=ref, x=x, y=y, verify_live=True)
        drag_screen: tuple[int, int] | None = None
        if drag_to is not None:
            if not isinstance(drag_to, list) or len(drag_to) != 2:
                raise ValidationError("drag_to 必须是长度为 2 的截图坐标 [x2, y2]")
            if self.frame is None:
                raise ConflictError("拖拽坐标依赖最新截图，请先调用 desktop_snapshot")
            drag_screen = self.frame.to_screen(drag_to[0], drag_to[1])

        self._send("mouse_action", window.hwnd, sx, sy, button=button, clicks=clicks, drag_to=drag_screen)
        time.sleep(0.12)
        reply = {
            "status": "ok",
            "channel": "mouse",
            "button": button,
            "clicks": clicks,
            "target": {"ref": ref, "name": node["name"]} if node else {"x": x, "y": y},
            **({"drag_to": drag_to} if drag_to else {}),
        }
        if _observe:
            reply.update(self._observe_delta(window, before_public))
        return reply

    def type_text(
        self,
        *,
        text: str,
        ref: str | None = None,
        clear: bool = False,
        press_enter: bool = False,
        _observe: bool = True,
    ) -> dict[str, Any]:
        window = self._require_active()
        before_public = self._public_controls(self.nodes) if _observe else {}
        if press_enter and self.interaction != "takeover":
            raise ConflictError("not_sent: 回车需要前台接管授权")
        if ref:
            node = self.nodes.get(ref)
            if node is None:
                raise ConflictError(f"未找到控件引用 {ref!r}，请先调用 desktop_snapshot")
            if node.get("identity") and "set_value" in node["actions"] and (clear or not node.get("value")):
                # If press_enter is also requested, ensure target is in foreground BEFORE mutating value via UIA.
                if press_enter and self.interaction == "takeover" and self.driver.foreground_hwnd() != window.hwnd:
                    try:
                        self.driver.activate(window.hwnd)
                    except Exception:
                        pass
                res = self._send("semantic_action", window.hwnd, node["identity"], "set_value", text)
                if res == STALE:
                    raise ConflictError(f"输入框 {ref!r}（{node['name']}）已消失或变化，已中止输入，请重新观察")
                if res == DELIVERED:
                    if press_enter:
                        self._send("send_keys", window.hwnd, ["ENTER"])
                    reply = {"status": "ok", "channel": "uia", "ref": ref, "chars": len(text)}
                    if _observe:
                        reply.update(self._observe_delta(window, before_public))
                    return reply
            # Fallback: verify live bounds, click element center to focus, then inject Unicode keystrokes
            sx, sy, _ = self._screen_point_from_ref_or_xy(window=window, ref=ref, verify_live=True)
            self._send("mouse_action", window.hwnd, sx, sy, button="left", clicks=1)
            time.sleep(0.08)

        self._send("send_text", window.hwnd, text, clear=clear, press_enter=press_enter)
        reply = {
            "status": "ok",
            "channel": "keyboard",
            **({"ref": ref} if ref else {}),
            "chars": len(text),
            "press_enter": press_enter,
        }
        if _observe:
            reply.update(self._observe_delta(window, before_public))
        return reply

    def press_key(self, *, keys: list[str], _observe: bool = True) -> dict[str, Any]:
        window = self._require_active()
        before_public = self._public_controls(self.nodes) if _observe else {}
        self._send("send_keys", window.hwnd, keys)
        time.sleep(0.1)
        reply = {"status": "ok", "keys": [str(k).upper() for k in keys]}
        if _observe:
            reply.update(self._observe_delta(window, before_public))
        return reply

    def scroll(
        self,
        *,
        direction: str = "down",
        amount: int = 3,
        ref: str | None = None,
        x: float | None = None,
        y: float | None = None,
        _observe: bool = True,
    ) -> dict[str, Any]:
        if direction not in ("up", "down"):
            raise ValidationError("direction 必须是 'up' 或 'down'")
        steps = max(1, min(15, int(amount)))
        signed = steps if direction == "up" else -steps
        window = self._require_active()
        before_public = self._public_controls(self.nodes) if _observe else {}

        if ref:
            node = self.nodes.get(ref)
            if node is None:
                raise ConflictError(f"未找到控件引用 {ref!r}，请先调用 desktop_snapshot")
            if node.get("identity") and "scroll" in node["actions"]:
                res = self._send("semantic_action", window.hwnd, node["identity"], "scroll", signed)
                if res == STALE:
                    raise ConflictError(f"滚动容器 {ref!r} 已失效或变化，请重新观察")
                if res == DELIVERED:
                    reply = {"status": "ok", "channel": "uia", "direction": direction, "amount": steps}
                    if _observe:
                        reply.update(self._observe_delta(window, before_public))
                    return reply
            sx, sy, _ = self._screen_point_from_ref_or_xy(window=window, ref=ref, verify_live=True)
        elif x is not None and y is not None:
            sx, sy, _ = self._screen_point_from_ref_or_xy(window=window, x=x, y=y)
        else:
            left, top, right, bottom = window.bounds
            sx, sy = (left + right) // 2, (top + bottom) // 2

        self._send("mouse_scroll", window.hwnd, sx, sy, signed)
        time.sleep(0.1)
        reply = {"status": "ok", "channel": "mouse_wheel", "direction": direction, "amount": steps}
        if _observe:
            reply.update(self._observe_delta(window, before_public))
        return reply

    def run_steps(
        self,
        *,
        steps: list[dict[str, Any]],
        snapshot_after: str = "none",
    ) -> list[dict[str, Any]]:
        """Execute 1-10 sequential desktop actions with inter-step TOCTOU guards and combined diff."""
        if not isinstance(steps, list) or not (1 <= len(steps) <= 10):
            raise ValidationError("steps 必须是包含 1 到 10 个动作的数组")
        if snapshot_after not in ("none", "tree", "hybrid", "screenshot"):
            raise ValidationError("snapshot_after 必须是 none、tree、hybrid 或 screenshot")

        allowed_actions = {"click", "type", "key", "scroll", "wait"}
        # Preflight validate every step before sending any input to the OS.
        for idx, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                raise ValidationError(f"第 {idx} 步必须是对象")
            act = step.get("action")
            if act not in allowed_actions:
                raise ValidationError(f"第 {idx} 步 action 无效：{act!r}，可选 {sorted(allowed_actions)}")
            if act == "type" and not isinstance(step.get("text"), str):
                raise ValidationError(f"第 {idx} 步 type 缺少字符串参数 text")
            if act == "key" and (not isinstance(step.get("keys"), list) or not step["keys"]):
                raise ValidationError(f"第 {idx} 步 key 缺少非空数组参数 keys")
            if act == "wait":
                ms = step.get("duration_ms", 300)
                if not isinstance(ms, int) or isinstance(ms, bool) or not (10 <= ms <= 3000):
                    raise ValidationError(f"第 {idx} 步 wait 的 duration_ms 须为 10 到 3000 的整数")
            if act == "click" and not step.get("ref") and (step.get("x") is None or step.get("y") is None):
                raise ValidationError(f"第 {idx} 步 click 必须提供 ref 或 (x, y)")

        start_window = self._require_active()
        start_public = self._public_controls(self.nodes)

        results: list[dict[str, Any]] = []
        failed_at: int | None = None
        error_msg = ""

        for idx, step in enumerate(steps, 1):
            act = step["action"]
            # Each step tracks its own delivery boundary so a pre-send guard failure
            # on step N (e.g. a popup opened by step N-1) reports `partial` with
            # `completed=N-1` instead of falsely escalating to `UnknownDelivery`.
            self._sent = False
            try:
                if act == "click":
                    res = self.click(
                        ref=step.get("ref"),
                        x=step.get("x"),
                        y=step.get("y"),
                        button=step.get("button", "left"),
                        clicks=step.get("clicks", 1),
                        drag_to=step.get("drag_to"),
                        _observe=False,
                    )
                elif act == "type":
                    res = self.type_text(
                        text=step["text"],
                        ref=step.get("ref"),
                        clear=bool(step.get("clear", False)),
                        press_enter=bool(step.get("press_enter", False)),
                        _observe=False,
                    )
                elif act == "key":
                    res = self.press_key(keys=step["keys"], _observe=False)
                elif act == "scroll":
                    res = self.scroll(
                        direction=step.get("direction", "down"),
                        amount=int(step.get("amount", 3)),
                        ref=step.get("ref"),
                        x=step.get("x"),
                        y=step.get("y"),
                        _observe=False,
                    )
                else:  # wait
                    ms = int(step.get("duration_ms", 300))
                    time.sleep(ms / 1000.0)
                    res = {"status": "ok", "channel": "wait", "duration_ms": ms}
                results.append({"step": idx, "action": act, "delivery": "delivered", **res})
            except UnknownDelivery:
                raise
            except Exception as exc:
                failed_at = idx
                popup = self._detect_same_process_popup(start_window)
                if popup is not None:
                    error_msg = (
                        f"第 {idx - 1} 步触发了新窗口或弹窗（{popup.title or popup.program}），"
                        f"第 {idx} 步未发送，已中止剩余步骤，请先查看最新界面"
                    )
                else:
                    error_msg = getattr(exc, "message", None) or str(exc) or type(exc).__name__
                break

            # Inter-step TOCTOU guard before advancing to the next action in the batch.
            if idx < len(steps):
                popup = self._detect_same_process_popup(start_window)
                if popup is not None:
                    failed_at = idx + 1
                    error_msg = f"第 {idx} 步触发了新窗口或弹窗（{popup.title or popup.program}），已中止剩余步骤，请先查看最新界面"
                    break
                next_ref = steps[idx].get("ref")
                if next_ref:
                    try:
                        self._resolve_live_ref(start_window, next_ref)
                    except Exception as exc:
                        failed_at = idx + 1
                        error_msg = getattr(exc, "message", None) or str(exc)
                        break

        summary: dict[str, Any] = {
            "status": "partial" if failed_at is not None else "ok",
            "completed": len(results),
            "total": len(steps),
            "results": results,
        }
        if failed_at is not None:
            summary["failed_at"] = failed_at
            summary["error"] = error_msg

        # Always attach combined incremental diff relative to before Step 1 (unless full snapshot requested).
        if snapshot_after == "none":
            summary.update(self._observe_delta(start_window, start_public))
            return [text_content(json.dumps(summary, ensure_ascii=False))]

        blocks: list[dict[str, Any]] = [text_content(json.dumps(summary, ensure_ascii=False))]
        try:
            blocks.extend(self.snapshot(mode=snapshot_after))
        except Exception as exc:
            blocks.append(text_content(f"[执行后快照获取失败：{getattr(exc, 'message', str(exc))}]"))
        return blocks

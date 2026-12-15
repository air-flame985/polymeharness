"""Tests for the standalone Windows Desktop Computer Use MCP server."""
from __future__ import annotations

import base64
from io import BytesIO
import json
import os
import sys
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.errors import ConflictError, PermissionError_, ValidationError
from mcp_servers.desktop.driver import DELIVERED, NOT_SENT, STALE
from mcp_servers.desktop.policy import check_target_allowed
from mcp_servers.desktop.server import create_desktop_mcp_server
from mcp_servers.desktop.session import DesktopSession
from mcp_servers.desktop.types import ControlNode, ControlTree, Frame, WindowInfo


class FakeDesktopDriver:
    def __init__(self):
        self.editor = WindowInfo(
            hwnd=0x101,
            pid=9001,
            started=100,
            executable=r"C:\Program Files\Chrome\chrome.exe",
            window_class="Chrome_WidgetWin_1",
            title="Docs - Google Chrome",
            bounds=(-400, 100, 600, 900),
        )
        self.notepad = WindowInfo(
            hwnd=0x202,
            pid=9002,
            started=200,
            executable=r"C:\Windows\System32\notepad.exe",
            window_class="Notepad",
            title="notes.txt - Notepad",
            bounds=(100, 100, 900, 700),
        )
        self.windows = [self.editor, self.notepad]
        self.fg = self.editor.hwnd
        self.nodes = [
            ControlNode("btn-save", "", "Button", "Save", (-300, 200, -100, 300), ("click",)),
            ControlNode("canvas-box", "", "Custom", "Canvas Toolbar", (-100, 200, 100, 300), ()),
            ControlNode("edit-input", "", "Edit", "Title", (0, 350, 400, 410), ("set_value",), value=""),
            ControlNode("pwd-input", "", "Edit", "Secret", (0, 450, 400, 500), ("set_value",), value="hunter2", protected=True),
        ]
        self.tree_complete = False  # Partial tree (e.g. GPU canvas) must NEVER block screenshots
        self.uia_calls: list[tuple] = []
        self.mouse_calls: list[tuple] = []
        self.key_calls: list[list[str]] = []
        self.text_calls: list[tuple] = []
        self.scroll_calls: list[tuple] = []
        self.uia_result = DELIVERED

    def list_windows(self) -> list[WindowInfo]:
        return list(self.windows)

    def foreground_hwnd(self) -> int:
        return self.fg

    def identify(self, hwnd: int) -> WindowInfo:
        for w in self.windows:
            if w.hwnd == hwnd:
                check_target_allowed(w)
                return w
        raise ValidationError("window closed")

    def activate(self, hwnd: int) -> WindowInfo:
        win = self.identify(hwnd)
        self.fg = win.hwnd
        return win

    def launch_app(self, query: str) -> WindowInfo:
        calc = WindowInfo(
            hwnd=0x303,
            pid=9003,
            started=300,
            executable=r"C:\Windows\System32\calc.exe",
            window_class="ApplicationFrameWindow",
            title="Calculator",
            bounds=(200, 200, 600, 700),
        )
        self.windows.append(calc)
        self.fg = calc.hwnd
        return calc

    def tree(self, hwnd: int) -> ControlTree:
        self.identify(hwnd)
        return ControlTree(list(self.nodes), complete=self.tree_complete)

    def capture(self, hwnd: int, *, allow_activation=True) -> tuple[Frame, bytes]:
        win = self.identify(hwnd)
        left, top, right, bottom = win.bounds
        dw, dh = right - left, bottom - top
        # Simulate 2x downscaling from desktop pixels to delivered screenshot pixels
        iw, ih = dw // 2, dh // 2
        img = Image.new("RGB", (iw, ih), "navy")
        buf = BytesIO()
        img.save(buf, format="PNG")
        return Frame((left, top), (dw, dh), (iw, ih), 144, (dw, dh)), buf.getvalue()

    def semantic_action(self, hwnd: int, identity: str, action: str, parameter=None) -> str:
        self.uia_calls.append((hwnd, identity, action, parameter))
        return self.uia_result

    def mouse_action(self, hwnd: int, sx: int, sy: int, *, button="left", clicks=1, drag_to=None) -> None:
        self.mouse_calls.append((hwnd, sx, sy, button, clicks, drag_to))

    def mouse_scroll(self, hwnd: int, sx: int, sy: int, delta_steps: int) -> None:
        self.scroll_calls.append((hwnd, sx, sy, delta_steps))

    def send_keys(self, hwnd: int, keys: list[str]) -> None:
        self.key_calls.append(keys)

    def send_text(self, hwnd: int, text: str, *, clear=False, press_enter=False) -> None:
        self.text_calls.append((hwnd, text, clear, press_enter))


class DesktopMCPTests(unittest.TestCase):
    def setUp(self):
        self.driver = FakeDesktopDriver()
        self.session = DesktopSession(driver=self.driver, interaction="takeover", require_grant=False)
        self.server = create_desktop_mcp_server(self.session)

    def _call(self, name: str, arguments: dict | None = None) -> dict:
        reply = self.server.handle_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        })
        assert reply is not None
        return reply["result"]

    def test_launch_tracks_new_handle_and_hybrid_survives_timeout(self):
        from dataclasses import replace
        from unittest.mock import Mock
        main = replace(self.driver.editor, hwnd=777)
        self.driver.windows = [main]
        self.driver.fg = main.hwnd
        self.assertTrue(self.session._await_ready(self.driver.editor)["ready"])
        self.assertEqual(self.session.active_window, main)
        self.driver.capture = Mock(side_effect=ConflictError("capture timeout"))
        payload = json.loads(self.session.snapshot(mode="hybrid")[0]["text"])
        self.assertEqual(payload["status"], "partial")
        self.assertTrue(payload["controls"])
        self.assertIsNone(self.session.frame)
        self.driver.tree = Mock(side_effect=ConflictError("tree timeout"))
        with self.assertRaises(ConflictError):
            self.session.snapshot(mode="hybrid")

    def test_delayed_dialog_and_tree_failure(self):
        from dataclasses import replace
        from unittest.mock import Mock
        self.session.snapshot()
        dialog = replace(self.driver.editor, hwnd=778, title="New document")
        self.driver.windows.append(dialog)
        self.driver.foreground_hwnd = Mock(side_effect=[self.driver.fg, dialog.hwnd])
        self.assertTrue(self.session.press_key(keys=["CTRL", "N"])["window_changed"])
        self.driver.tree = Mock(side_effect=ConflictError("tree timeout"))
        self.assertEqual(len(self.session.snapshot(mode="hybrid")), 2)

    def test_auto_versioned_observation(self):
        first = json.loads(self.session.snapshot(mode="auto")[0]["text"])
        self.assertNotIn("image_size", first)
        reply = self._call("desktop_click", {"ref": "e1", "snapshot_id": first["snapshot_id"]})
        delta = json.loads(reply["content"][0]["text"])
        self.assertEqual(delta["base_snapshot_id"], first["snapshot_id"])
        self.assertNotEqual(delta["snapshot_id"], first["snapshot_id"])
        stale = self._call("desktop_click", {"ref": "e1", "snapshot_id": first["snapshot_id"]})
        self.assertTrue(stale["isError"])
        self.assertEqual(len(self.driver.uia_calls), 1)
        self.driver.nodes.clear()
        self.assertEqual(len(self.session.snapshot(mode="auto")), 2)

    def test_assist_never_injects_and_observe_blocks_actions(self):
        self.session.interaction = "assist"
        self.session.snapshot()
        with self.assertRaises(ConflictError):
            self.session.type_text(text="blocked", ref="e3", press_enter=True)
        with self.assertRaises(ConflictError):
            self.session.click(ref="e2")
        self.assertFalse(self.driver.mouse_calls or self.driver.uia_calls)
        reply = self._call("desktop_click", {"ref": "e1", "expect_name": "Save"})
        self.assertEqual(json.loads(reply["content"][0]["text"])["delivery"], "verified")
        self.session.interaction = "observe"
        with self.assertRaises(ConflictError):
            self.session.click(ref="e1")
        self.assertEqual(len(self.driver.uia_calls), 1)

    def test_unknown_delivery_stops_batch_without_fallback(self):
        from unittest.mock import Mock
        self.session.snapshot()
        self.driver.semantic_action = Mock(side_effect=TimeoutError())
        with self.assertRaisesRegex(ConflictError, "unknown"):
            self.session.run_steps(steps=[{"action": "click", "ref": "e1"}, {"action": "key", "keys": ["ENTER"]}])
        self.assertEqual(self.driver.semantic_action.call_count, 1)
        self.assertFalse(self.driver.mouse_calls or self.driver.key_calls)

    def test_scoped_grant_requires_latest_version_and_rejects_cross_app(self):
        from dataclasses import replace
        desk = DesktopSession(self.driver)
        with self.assertRaises(ConflictError):
            desk.snapshot()
        desk.focus_window(app="chrome.exe")
        meta = json.loads(desk.snapshot()[0]["text"])
        with self.assertRaises(ConflictError):
            desk.snapshot(hwnd="0x202")
        with self.assertRaises(ConflictError):
            desk.checked_action(desk.click, ref="e1")
        self.driver.windows[0] = replace(self.driver.editor, started=999)
        with self.assertRaises(ConflictError):
            desk.checked_action(desk.click, ref="e1", snapshot_id=meta["snapshot_id"])
        self.assertFalse(self.driver.uia_calls)

    def test_default_server_grant_and_restart(self):
        self.server = create_desktop_mcp_server(DesktopSession(self.driver))
        self.assertTrue(self._call("desktop_snapshot")["isError"])
        grant = self._call("desktop_focus_window", {"app": "chrome.exe"})
        self.assertFalse(grant["isError"])
        result = self._call("desktop_snapshot", {"mode": "auto"})
        version = json.loads(result["content"][0]["text"])["snapshot_id"]
        self.assertTrue(self._call("desktop_key", {"keys": ["ENTER"], "snapshot_id": version})["isError"])
        self.assertFalse(self._call("desktop_click", {"ref": "e1", "snapshot_id": version})["isError"])
        self.server.close()
        self.server = create_desktop_mcp_server(DesktopSession(self.driver))
        self.assertTrue(self._call("desktop_snapshot")["isError"])
        self.assertFalse(self.driver.key_calls)

    def test_restore_only_from_matching_approval_terminal(self):
        from unittest.mock import Mock
        from mcp_servers.desktop.driver import WindowsDriver, InputNotSent
        driver = self.driver
        driver.gui = Mock()
        driver.gui.GetClassName.return_value = "CASCADIA_HOSTING_WINDOW_CLASS"
        driver.gui.IsIconic.return_value = False
        driver.gui.IsWindowEnabled.return_value = True
        driver.gui.SetForegroundWindow.side_effect = driver.activate
        driver.process = Mock()
        driver.process.GetWindowThreadProcessId.return_value = (12, 35)
        driver.api = Mock()
        driver.api.GetAsyncKeyState.return_value = 0
        driver._ensure_foreground = WindowsDriver._ensure_foreground.__get__(driver)
        driver.restore_after_approval = WindowsDriver.restore_after_approval.__get__(driver)
        desk = DesktopSession(driver)
        desk.focus_window(app="chrome.exe", interaction="takeover")
        meta = json.loads(desk.snapshot(mode="screenshot")[0]["text"])
        driver.fg = 77
        with self.assertRaises(InputNotSent):
            driver.restore_after_approval(driver.editor, (77, 36))
        with self.assertRaises(InputNotSent):
            driver.restore_after_approval(driver.editor, (78, 35))
        driver.gui.SetForegroundWindow.assert_not_called()
        desk.checked_action(desk.click, snapshot_id=meta["snapshot_id"], _approval_terminal=(77, 35), x=100, y=75)
        driver.gui.SetForegroundWindow.assert_called_once_with(driver.editor.hwnd)
        self.assertEqual(len(driver.mouse_calls), 1)

    def test_approved_coordinates_reject_changed_content(self):
        from unittest.mock import Mock
        self.session.snapshot(mode="screenshot")
        self.driver.restore_after_approval = Mock()
        changed = BytesIO()
        Image.new("RGB", (500, 400), "white").save(changed, "PNG")
        self.driver.capture = Mock(return_value=(self.session.frame, changed.getvalue()))
        with self.assertRaisesRegex(ConflictError, "not_sent"):
            self.session.checked_action(self.session.click, snapshot_id=self.session.snapshot_id,
                                        _approval_terminal=(77, 35), x=100, y=75)
        self.assertFalse(self.driver.mouse_calls)

    def test_not_sent_vs_partially_delivered(self):
        from unittest.mock import Mock
        from mcp_servers.desktop.driver import InputNotSent
        from mcp_servers.desktop.session import UnknownDelivery
        self.session.snapshot(mode="screenshot")
        self.driver.mouse_action = Mock(side_effect=InputNotSent("focus changed"))
        with self.assertRaisesRegex(ConflictError, "not_sent"):
            self.session.checked_action(self.session.click, x=100, y=75)
        self.session.snapshot()
        self.driver.send_keys = Mock(side_effect=InputNotSent("focus changed"))
        with self.assertRaises(UnknownDelivery):
            self.session.checked_action(self.session.type_text, text="abc", ref="e3", press_enter=True)
        self.assertEqual(len(self.driver.uia_calls), 1)

    def test_policy_blocks_host_and_uac_but_allows_browsers_and_editors(self):
        # Browsers and editors are normal desktop targets, no longer banned!
        check_target_allowed(self.driver.editor)  # chrome.exe
        check_target_allowed(self.driver.notepad)

        # Self/parent PID and UAC consent.exe are blocked
        self_win = WindowInfo(1, os.getpid(), 1, r"C:\Python\python.exe", "ConsoleWindowClass", "Polyme")
        with self.assertRaises(PermissionError_):
            check_target_allowed(self_win)

        uac_win = WindowInfo(2, 4444, 1, r"C:\Windows\System32\consent.exe", "Credential Dialog", "UAC")
        with self.assertRaises(PermissionError_):
            check_target_allowed(uac_win)

        # Terminal emulators are hard-blocked to prevent GUI bypass of shell approval
        for exe, cls in (
            (r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe", "ConsoleWindowClass"),
            (r"C:\Windows\System32\cmd.exe", "ConsoleWindowClass"),
            (r"C:\Program Files\WindowsApps\wt.exe", "CASCADIA_HOSTING_WINDOW_CLASS"),
        ):
            term = WindowInfo(3, 5555, 1, exe, cls, "Terminal")
            with self.assertRaises(PermissionError_):
                check_target_allowed(term)

    def test_snapshot_defaults_to_tree_and_hints_screenshot_when_controls_sparse(self):
        # Default mode is tree-only (zero screenshot image block, works with text-only LLMs)
        blocks = self.session.snapshot()
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["type"], "text")
        meta = json.loads(blocks[0]["text"])
        self.assertEqual(meta["mode"], "tree")
        # FakeDesktopDriver has only 2 actionable controls -> includes helpful screenshot hint
        self.assertIn("hint", meta)
        self.assertIn("screenshot", meta["hint"])

    def test_bidirectional_frame_coordinates_align_controls_with_screenshot(self):
        # Window at negative multi-monitor origin (-400, 100) size 1000x800, screenshot 500x400
        blocks = self.session.snapshot(mode="hybrid")
        self.assertEqual(len(blocks), 2)
        meta = json.loads(blocks[0]["text"])
        self.assertEqual(meta["image_size"], [500, 400])
        # Partial UIA tree + password node does NOT block screenshot, and masks password!
        self.assertFalse(meta["tree_complete"])
        self.assertEqual(blocks[1]["type"], "image")
        self.assertTrue(len(base64.b64decode(blocks[1]["data"])) > 50)

        controls = meta["controls"]
        # Password control is non-actionable and never leaks its secret value
        self.assertNotIn("hunter2", json.dumps(controls))

        # Button bounds (-300, 200, -100, 300) -> screen center (-200, 250) -> image center (100, 75)
        save_entry = next(v for v in controls.values() if v["name"] == "Save")
        self.assertEqual(save_entry["center"], [100, 75])

        # Clicking at that exact screenshot coordinate maps back to physical (-200, 250)!
        self.session.click(x=100, y=75)
        self.assertEqual(self.driver.mouse_calls[-1][:3], (0x101, -200, 250))

    def test_click_routes_uia_first_and_automatically_falls_back_to_mouse(self):
        meta = json.loads(self.session.snapshot(mode="hybrid")[0]["text"])
        save_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Save")
        canvas_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Canvas Toolbar")

        # 1. Button with UIA Invoke -> clean semantic UIA call, zero mouse movement
        res1 = self.session.click(ref=save_ref)
        self.assertEqual(res1["channel"], "uia")
        self.assertEqual(len(self.driver.uia_calls), 1)
        self.assertEqual(len(self.driver.mouse_calls), 0)

        # 2. Custom control without UIA Invoke -> automatic mouse click at element center (0, 250)
        res2 = self.session.click(ref=canvas_ref)
        self.assertEqual(res2["channel"], "mouse")
        self.assertEqual(self.driver.mouse_calls[-1][:3], (0x101, 0, 250))

        # 3. Right-click on UIA button -> automatic mouse right-click at button center (-200, 250)
        res3 = self.session.click(ref=save_ref, button="right")
        self.assertEqual(res3["channel"], "mouse")
        self.assertEqual(self.driver.mouse_calls[-1][:5], (0x101, -200, 250, "right", 1))

        # 4. If UIA Invoke returns NOT_SENT at runtime -> automatic mouse fallback
        self.driver.uia_result = NOT_SENT
        res4 = self.session.click(ref=save_ref)
        self.assertEqual(res4["channel"], "mouse")

    def test_type_routes_uia_value_or_unicode_keyboard_fallback(self):
        meta = json.loads(self.session.snapshot(mode="tree")[0]["text"])
        edit_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Title")
        canvas_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Canvas Toolbar")

        # UIA SetValue + optional Enter key
        res1 = self.session.type_text(text="你好 Polyme MCP！", ref=edit_ref, press_enter=True)
        self.assertEqual(res1["channel"], "uia")
        self.assertEqual(self.driver.uia_calls[-1][2:], ("set_value", "你好 Polyme MCP！"))
        self.assertEqual(self.driver.key_calls[-1], ["ENTER"])

        # Non-ValuePattern control -> clicks control center then types via Unicode SendInput
        res2 = self.session.type_text(text="Canvas Label", ref=canvas_ref, clear=True)
        self.assertEqual(res2["channel"], "keyboard")
        self.assertEqual(self.driver.text_calls[-1], (0x101, "Canvas Label", True, False))

    def test_mcp_server_jsonrpc_protocol_and_annotations(self):
        init = self.server.handle_message({
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        })
        self.assertEqual(init["result"]["serverInfo"]["name"], "polyme-desktop")

        listed = self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in listed["result"]["tools"]}
        self.assertEqual(
            set(tools),
            {
                "desktop_list_windows",
                "desktop_focus_window",
                "desktop_snapshot",
                "desktop_click",
                "desktop_type",
                "desktop_key",
                "desktop_scroll",
                "desktop_run_steps",
            },
        )
        self.assertTrue(tools["desktop_list_windows"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools["desktop_snapshot"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["desktop_click"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["desktop_run_steps"]["annotations"]["readOnlyHint"])

        # Launch via MCP tools/call
        launched = self._call("desktop_focus_window", {"app": "Calculator", "launch": True, "interaction": "takeover"})
        self.assertFalse(launched["isError"])
        self.assertEqual(json.loads(launched["content"][0]["text"])["status"], "launched")

        # Stale ref error returns isError=True cleanly instead of crashing server
        err = self._call("desktop_click", {"ref": "e999"})
        self.assertTrue(err["isError"])
        self.assertIn("desktop_snapshot", err["content"][0]["text"])

    def test_run_steps_preflight_execution_partial_failure_and_snapshot_after(self):
        meta = json.loads(self.session.snapshot(mode="tree")[0]["text"])
        edit_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Title")
        save_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Save")

        # 1. Preflight rejects malformed step list BEFORE dispatching step 1
        with self.assertRaises(ValidationError):
            self.session.run_steps(steps=[
                {"action": "click", "ref": save_ref},
                {"action": "type"},  # missing text
            ])
        self.assertEqual(self.driver.uia_calls, [])

        # 2. Multi-step execution + snapshot_after="tree" in one call
        blocks = self.session.run_steps(
            steps=[
                {"action": "type", "ref": edit_ref, "text": "Report"},
                {"action": "wait", "duration_ms": 10},
                {"action": "click", "ref": save_ref},
                {"action": "key", "keys": ["CTRL", "S"]},
            ],
            snapshot_after="tree",
        )
        self.assertEqual(len(blocks), 2)
        summary = json.loads(blocks[0]["text"])
        self.assertEqual(summary["status"], "ok")
        self.assertEqual((summary["completed"], summary["total"]), (4, 4))
        self.assertEqual(len(self.driver.uia_calls), 2)
        self.assertEqual(self.driver.key_calls[-1], ["CTRL", "S"])
        after_snap = json.loads(blocks[1]["text"])
        self.assertEqual(after_snap["mode"], "tree")

        # 3. Mid-sequence failure stops immediately and reports exact partial progress
        partial_blocks = self.session.run_steps(steps=[
            {"action": "click", "ref": save_ref},
            {"action": "click", "ref": "e999"},  # fails here
            {"action": "key", "keys": ["ENTER"]},  # must NOT run
        ])
        partial = json.loads(partial_blocks[0]["text"])
        self.assertEqual(partial["status"], "partial")
        self.assertEqual((partial["completed"], partial["total"], partial["failed_at"]), (1, 3, 2))
        self.assertEqual(self.driver.key_calls[-1], ["CTRL", "S"])  # ENTER did not execute

    def test_toctou_stale_ref_blocks_mouse_fallback_and_moved_ref_uses_live_bounds(self):
        meta = json.loads(self.session.snapshot(mode="tree")[0]["text"])
        save_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Save")
        canvas_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Canvas Toolbar")

        # 1. If UIA reports STALE (button vanished/changed), MUST raise ConflictError and NOT fall back to mouse!
        self.driver.uia_result = STALE
        with self.assertRaises(ConflictError):
            self.session.click(ref=save_ref)
        self.assertEqual(self.driver.mouse_calls, [])
        self.driver.uia_result = DELIVERED

        # 2. Custom control shifts position before click -> uses fresh live bounds center (100, 350), not stale (0, 250)
        self.driver.nodes[1] = ControlNode("canvas-box", "", "Custom", "Canvas Toolbar", (0, 300, 200, 400), ())
        res = self.session.click(ref=canvas_ref)
        self.assertEqual(res["channel"], "mouse")
        self.assertEqual(self.driver.mouse_calls[-1][:3], (0x101, 100, 350))

        # 3. Custom control disappears completely -> blocks mouse click (TOCTOU prevented!)
        self.driver.nodes = [n for n in self.driver.nodes if n.identity != "canvas-box"]
        mouse_before = len(self.driver.mouse_calls)
        with self.assertRaises(ConflictError):
            self.session.click(ref=canvas_ref)
        self.assertEqual(len(self.driver.mouse_calls), mouse_before)

    def test_post_action_incremental_diff_and_same_process_popup_detection(self):
        meta = json.loads(self.session.snapshot(mode="tree")[0]["text"])
        save_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Save")
        edit_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Title")

        # 1. No UI change -> compact changed=False without repeating controls
        same = self.session.click(ref=save_ref)
        self.assertFalse(same["changed"])
        self.assertNotIn("diff", same)
        self.assertNotIn("controls", same)

        # 2. Local change (new menu item + updated edit value) -> compact diff with new ref ready to use!
        orig_semantic = self.driver.semantic_action

        def semantic_with_mutation(hwnd, identity, action, parameter=None):
            res = orig_semantic(hwnd, identity, action, parameter)
            self.driver.nodes[2] = ControlNode("edit-input", "", "Edit", "Title", (0, 350, 400, 410), ("set_value",), value="Updated")
            self.driver.nodes.append(ControlNode("menu-export", "", "MenuItem", "Export PDF", (-200, 310, -50, 340), ("click",)))
            return res

        self.driver.semantic_action = semantic_with_mutation
        mutated = self.session.click(ref=save_ref)
        self.assertTrue(mutated["changed"])
        self.assertIn("diff", mutated)
        self.assertEqual(mutated["diff"]["changed"][edit_ref]["value"], "Updated")
        added_refs = mutated["diff"]["added"]
        self.assertEqual(len(added_refs), 1)
        new_ref = next(iter(added_refs))
        self.assertEqual(added_refs[new_ref]["name"], "Export PDF")

        # 3. Same-process popup dialog opens -> window_changed=True + fresh dialog controls
        dialog = WindowInfo(
            hwnd=0x909, pid=self.driver.editor.pid, started=self.driver.editor.started,
            executable=self.driver.editor.executable, window_class="#32770",
            title="Confirm Save", bounds=(200, 200, 500, 400),
        )
        self.driver.windows.append(dialog)

        def semantic_opens_dialog(hwnd, identity, action, parameter=None):
            res = orig_semantic(hwnd, identity, action, parameter)
            self.driver.fg = dialog.hwnd
            self.driver.nodes = [ControlNode("dlg-ok", "", "Button", "OK", (260, 320, 340, 360), ("click",))]
            return res

        self.driver.semantic_action = semantic_opens_dialog
        popped = self.session.click(ref=save_ref)
        self.assertTrue(popped["window_changed"])
        self.assertEqual(popped["window"]["title"], "Confirm Save")
        self.assertEqual(next(iter(popped["controls"].values()))["name"], "OK")

    def test_run_steps_interstep_toctou_aborts_on_popup_and_returns_delta(self):
        meta = json.loads(self.session.snapshot(mode="tree")[0]["text"])
        save_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Save")
        edit_ref = next(k for k, v in meta["controls"].items() if v["name"] == "Title")

        dialog = WindowInfo(
            hwnd=0x910, pid=self.driver.editor.pid, started=self.driver.editor.started,
            executable=self.driver.editor.executable, window_class="#32770",
            title="Overwrite?", bounds=(200, 200, 500, 400),
        )
        self.driver.windows.append(dialog)
        orig_semantic = self.driver.semantic_action

        def step1_opens_popup(hwnd, identity, action, parameter=None):
            res = orig_semantic(hwnd, identity, action, parameter)
            self.driver.fg = dialog.hwnd
            self.driver.nodes = [ControlNode("dlg-yes", "", "Button", "Overwrite", (260, 320, 340, 360), ("click",))]
            return res

        self.driver.semantic_action = step1_opens_popup
        blocks = self.session.run_steps(steps=[
            {"action": "click", "ref": save_ref},
            {"action": "type", "ref": edit_ref, "text": "MUST_NOT_TYPE_INTO_POPUP"},
        ])
        res = json.loads(blocks[0]["text"])
        self.assertEqual(res["status"], "partial")
        self.assertEqual((res["completed"], res["total"], res["failed_at"]), (1, 2, 2))
        self.assertTrue(res["window_changed"])
        self.assertEqual(res["window"]["title"], "Overwrite?")
        self.assertEqual(self.driver.text_calls, [])  # Step 2 never fired!

    def test_restore_accepts_ide_terminal_and_same_process_modal_foreground(self):
        from unittest.mock import Mock
        from mcp_servers.desktop.driver import WindowsDriver, InputNotSent
        driver = self.driver
        driver.gui = Mock()
        driver.gui.GetClassName.return_value = "Chrome_WidgetWin_1"  # VS Code / Antigravity / Cursor
        driver.gui.IsIconic.return_value = False
        driver.gui.IsWindowEnabled.return_value = True
        driver.gui.SetForegroundWindow.side_effect = driver.activate
        driver.process = Mock()
        driver.process.GetWindowThreadProcessId.return_value = (12, 35)
        driver.api = Mock()
        driver.api.GetAsyncKeyState.return_value = 0
        driver._ensure_foreground = WindowsDriver._ensure_foreground.__get__(driver)
        driver.restore_after_approval = WindowsDriver.restore_after_approval.__get__(driver)

        driver.fg = 77
        # Exact (hwnd, pid) match succeeds even when terminal class is an IDE window
        driver.restore_after_approval(driver.editor, (77, 35))
        self.assertEqual(driver.fg, driver.editor.hwnd)

        # Same-process modal dialog (e.g., Color Picker / New Document) passes _ensure_foreground
        modal = WindowInfo(
            hwnd=0x920, pid=driver.editor.pid, started=driver.editor.started,
            executable=driver.editor.executable, window_class="#32770",
            title="Color Picker", bounds=(200, 200, 560, 480),
        )
        driver.windows.append(modal)
        driver.fg = modal.hwnd
        self.assertEqual(driver._ensure_foreground(driver.editor.hwnd), driver.editor)

        # Different-process foreground window is still rejected
        driver.fg = driver.notepad.hwnd
        with self.assertRaises(InputNotSent):
            driver._ensure_foreground(driver.editor.hwnd)

    def test_window_picker_prefers_main_canvas_over_floating_toolbar_and_follows_modal(self):
        toolbar = WindowInfo(
            hwnd=0x501, pid=4001, started=10,
            executable=r"C:\Adobe\Photoshop.exe", window_class="OWL.Dock",
            title="起始栏", bounds=(0, 0, 180, 50),
        )
        main_win = WindowInfo(
            hwnd=0x502, pid=4001, started=10,
            executable=r"C:\Adobe\Photoshop.exe", window_class="Photoshop",
            title="未标题-1 @ 50%(RGB/8)", bounds=(0, 0, 1280, 720),
        )
        modal = WindowInfo(
            hwnd=0x503, pid=4001, started=10,
            executable=r"C:\Adobe\Photoshop.exe", window_class="#32770",
            title="新建文档", bounds=(200, 100, 1000, 620),
        )
        self.driver.windows = [toolbar, main_win]
        self.driver.fg = toolbar.hwnd  # Tiny floating toolbar is foreground
        desk = DesktopSession(self.driver)
        res = desk.focus_window(app="Photoshop", interaction="takeover")
        self.assertEqual(res["window"]["hwnd"], hex(main_win.hwnd))

        # snapshot(app="Photoshop") still picks the large main window over floating toolbar
        self.driver.fg = toolbar.hwnd
        snap = json.loads(desk.snapshot(app="Photoshop", mode="tree")[0]["text"])
        self.assertEqual(snap["window"]["hwnd"], hex(main_win.hwnd))

        # Once a same-process modal dialog opens in foreground, snapshot() auto-follows it
        self.driver.windows.append(modal)
        self.driver.fg = modal.hwnd
        snap2 = json.loads(desk.snapshot(mode="tree")[0]["text"])
        self.assertEqual(snap2["window"]["hwnd"], hex(modal.hwnd))
        self.assertEqual(snap2["window"]["title"], "新建文档")

    def test_not_sent_preserves_snapshot_id_and_type_activates_before_set_value(self):
        from unittest.mock import Mock
        from mcp_servers.desktop.driver import InputNotSent
        snap = json.loads(self.session.snapshot(mode="screenshot")[0]["text"])
        sid = snap["snapshot_id"]
        orig_mouse = self.driver.mouse_action
        self.driver.mouse_action = Mock(side_effect=InputNotSent("window not foreground"))
        with self.assertRaisesRegex(ConflictError, "not_sent"):
            self.session.checked_action(self.session.click, snapshot_id=sid, x=100, y=75)
        # Nothing was sent to OS, so snapshot_id stays valid for the next retry
        self.assertEqual(self.session.snapshot_id, sid)
        self.driver.mouse_action = orig_mouse

        # type_text with press_enter=True activates the target BEFORE UIA SetValue
        snap2 = json.loads(self.session.snapshot(mode="tree")[0]["text"])
        edit_ref = next(k for k, v in snap2["controls"].items() if v["name"] == "Title")
        self.driver.fg = self.driver.notepad.hwnd
        events: list[str] = []
        orig_activate = self.driver.activate
        orig_semantic = self.driver.semantic_action

        def track_activate(hwnd):
            events.append("activate")
            return orig_activate(hwnd)

        def track_semantic(hwnd, identity, action, parameter=None):
            events.append(f"semantic:{action}")
            return orig_semantic(hwnd, identity, action, parameter)

        self.driver.activate = track_activate
        self.driver.semantic_action = track_semantic
        self.session.checked_action(
            self.session.type_text, snapshot_id=snap2["snapshot_id"],
            ref=edit_ref, text="1e2a5a", clear=True, press_enter=True,
        )
        self.assertEqual(events[:2], ["activate", "semantic:set_value"])

    def test_await_ready_survives_splash_screen_replacement(self):
        from dataclasses import replace
        splash = replace(self.driver.editor, hwnd=0x700, title="Splash", bounds=(400, 300, 620, 420))
        main = replace(self.driver.editor, hwnd=0x701, title="Main App", bounds=(0, 0, 1280, 720))
        self.driver.windows = [splash]
        self.driver.fg = splash.hwnd
        calls = {"tree": 0}
        orig_tree = self.driver.tree

        def splash_then_main_tree(hwnd):
            calls["tree"] += 1
            if hwnd == splash.hwnd:
                self.driver.windows = [main]
                self.driver.fg = main.hwnd
                raise ConflictError("splash closed")
            return orig_tree(hwnd)

        self.driver.tree = splash_then_main_tree
        result = self.session._await_ready(splash)
        self.assertTrue(result["ready"])
        self.assertEqual(result["window"]["hwnd"], hex(main.hwnd))
        self.assertEqual(self.session.active_window, main)


if __name__ == "__main__":
    unittest.main()

"""Windows UIA, Per-Monitor DPI screen capture, input injection, and worker isolation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import replace
from hashlib import sha256
import json
import multiprocessing as mp
import os
from pathlib import Path, PureWindowsPath
import re
import string
import subprocess
from threading import Lock, Thread
import time
import unicodedata

from core.errors import AppError, ConfigurationError, ConflictError, ValidationError
from mcp_servers.desktop.policy import PROTECTED_SHELL_CLASSES, check_target_allowed
from mcp_servers.desktop.types import ControlNode, ControlTree, Frame, WindowInfo

NOT_SENT = "not_sent"
STALE = "stale"
DELIVERED = "delivered"
MAX_NODES = 512

VK_CODES: dict[str, int] = {
    **{c: ord(c) for c in string.ascii_uppercase + string.digits},
    "CTRL": 0x11, "CONTROL": 0x11,
    "SHIFT": 0x10,
    "ALT": 0x12, "MENU": 0x12,
    "WIN": 0x5B, "LWIN": 0x5B,
    "ENTER": 0x0D, "RETURN": 0x0D,
    "TAB": 0x09,
    "SPACE": 0x20,
    "BACKSPACE": 0x08, "BS": 0x08,
    "DELETE": 0x2E, "DEL": 0x2E,
    "ESC": 0x1B, "ESCAPE": 0x1B,
    "HOME": 0x24, "END": 0x23,
    "PAGE_UP": 0x21, "PGUP": 0x21,
    "PAGE_DOWN": 0x22, "PGDN": 0x22,
    "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
    "INSERT": 0x2D,
    "PLUS": 0xBB, "MINUS": 0xBD,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
}
EXTENDED_VKS = frozenset({0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B})
MODIFIER_VKS = frozenset({0x10, 0x11, 0x12, 0x5B})


class MouseInput(ct.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("data", wt.DWORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


class KeyInput(ct.Structure):
    _fields_ = [
        ("vk", wt.WORD), ("scan", wt.WORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


class InputPayload(ct.Union):
    _fields_ = [("mouse", MouseInput), ("key", KeyInput)]


class Input(ct.Structure):
    _anonymous_ = ("payload",)
    _fields_ = [("kind", wt.DWORD), ("payload", InputPayload)]


class InputNotSent(ConflictError):
    """A guard failed before the first input event was sent."""


class WindowsDriver:
    """Native Win32 + UI Automation driver with Per-Monitor DPI v2 support."""

    def __init__(self):
        if os.name != "nt":
            raise ConfigurationError("Windows Desktop MCP 仅支持 Windows 操作系统")
        try:
            import pythoncom
            import win32api
            import win32con
            import win32gui
            import win32process
            import win32ui
            from PIL import Image, ImageGrab
        except ImportError as exc:
            raise ConfigurationError("缺少桌面依赖，请安装 requirements-desktop.txt") from exc

        self.com, self.api, self.con = pythoncom, win32api, win32con
        self.gui, self.process, self.gdi = win32gui, win32process, win32ui
        self.Image, self.ImageGrab = Image, ImageGrab
        self.user = ct.WinDLL("user32", use_last_error=True)
        self.kernel = ct.WinDLL("kernel32", use_last_error=True)
        self._bind(self.user.SetThreadDpiAwarenessContext, [wt.HANDLE], wt.HANDLE)
        self._bind(self.user.GetWindowDpiAwarenessContext, [wt.HWND], wt.HANDLE)
        self._bind(self.user.GetDpiForWindow, [wt.HWND], wt.UINT)
        self._bind(self.user.IsHungAppWindow, [wt.HWND], wt.BOOL)
        self._bind(self.user.PrintWindow, [wt.HWND, wt.HDC, wt.UINT], wt.BOOL)
        self._bind(self.user.SendInput, [wt.UINT, ct.POINTER(Input), ct.c_int], wt.UINT)
        self._bind(
            self.kernel.QueryFullProcessImageNameW,
            [wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD)], wt.BOOL,
        )
        self._bind(self.kernel.OpenProcess, [wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE)
        self._bind(
            self.kernel.GetProcessTimes,
            [wt.HANDLE] + [ct.POINTER(wt.FILETIME)] * 4, wt.BOOL,
        )
        self._bind(
            self.kernel.GetApplicationUserModelId,
            [wt.HANDLE, ct.POINTER(wt.UINT), wt.LPWSTR], wt.LONG,
        )
        self._bind(self.kernel.CloseHandle, [wt.HANDLE], wt.BOOL)

    @staticmethod
    def _bind(function, args, returns):
        function.argtypes, function.restype = args, returns

    @contextmanager
    def _dpi_context(self, awareness):
        previous = self.user.SetThreadDpiAwarenessContext(awareness)
        if not previous:
            yield
            return
        try:
            yield
        finally:
            self.user.SetThreadDpiAwarenessContext(previous)

    def _physical_pixels(self):
        return self._dpi_context(ct.c_void_p(-4))

    def _inspect_hwnd(self, hwnd: int) -> WindowInfo:
        _, pid = self.process.GetWindowThreadProcessId(hwnd)
        proc = self.kernel.OpenProcess(0x1000, False, pid)
        if not proc:
            raise ValidationError(f"无法读取窗口 {hwnd:#x} 的进程信息")
        try:
            path = ct.create_unicode_buffer(32768)
            length = wt.DWORD(len(path))
            times = [wt.FILETIME() for _ in range(4)]
            if not (
                self.kernel.QueryFullProcessImageNameW(proc, 0, path, ct.byref(length))
                and self.kernel.GetProcessTimes(proc, *(ct.byref(t) for t in times))
            ):
                raise ValidationError("无法读取进程可执行文件路径")
            started = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            buf = ct.create_unicode_buffer(256)
            size = wt.UINT(len(buf))
            status = self.kernel.GetApplicationUserModelId(proc, ct.byref(size), buf)
            aumid = buf.value if status == 0 and "!" in buf.value else ""
            with self._physical_pixels():
                bounds = tuple(self.gui.GetWindowRect(hwnd))
            return WindowInfo(
                hwnd=hwnd,
                pid=pid,
                started=started,
                executable=path.value,
                window_class=self.gui.GetClassName(hwnd),
                title="",
                aumid=aumid,
                bounds=bounds,
            )
        finally:
            self.kernel.CloseHandle(proc)

    def identify(self, hwnd: int) -> WindowInfo:
        try:
            if not self.gui.IsWindow(hwnd):
                raise ValidationError(f"窗口句柄 {hwnd:#x} 不存在或已关闭")
            top = self.gui.GetAncestor(hwnd, 2) or hwnd
            root = self._inspect_hwnd(top)
            if root.window_class == "ApplicationFrameWindow":
                child = self.gui.FindWindowEx(top, 0, "Windows.UI.Core.CoreWindow", None)
                if child and self.gui.IsWindowVisible(child):
                    hosted = self._inspect_hwnd(child)
                    if hosted.pid != root.pid:
                        root = replace(hosted, hwnd=top, child_hwnd=child, bounds=root.bounds)
            info = replace(root, title=self.gui.GetWindowText(top)[:160])
            check_target_allowed(info)
            return info
        except self.gui.error as exc:
            raise ValidationError("窗口已关闭或无法访问") from exc

    def list_windows(self) -> list[WindowInfo]:
        found: list[WindowInfo] = []

        def visit(hwnd, _):
            if self.gui.IsWindowVisible(hwnd) and self.gui.GetWindowText(hwnd):
                try:
                    info = self.identify(hwnd)
                    left, top, right, bottom = info.bounds
                    if right - left > 20 and bottom - top > 20:
                        found.append(info)
                except (AppError, self.gui.error):
                    pass
            return True

        self.gui.EnumWindows(visit, None)
        return found

    def foreground_hwnd(self) -> int:
        fg = self.gui.GetForegroundWindow()
        return (self.gui.GetAncestor(fg, 2) or fg) if fg else 0

    def activate(self, hwnd: int) -> WindowInfo:
        window = self.identify(hwnd)
        if self.gui.IsIconic(window.hwnd):
            self.gui.ShowWindow(window.hwnd, self.con.SW_RESTORE)
            time.sleep(0.15)
        if self.foreground_hwnd() != window.hwnd:
            try:
                self.gui.SetForegroundWindow(window.hwnd)
            except self.gui.error:
                # Windows foreground lock fallback: simulate benign Alt tap then SetForegroundWindow
                try:
                    self.user.keybd_event(0x12, 0, 0, 0)
                    self.user.keybd_event(0x12, 0, 2, 0)
                    self.gui.SetForegroundWindow(window.hwnd)
                except Exception:
                    pass
            time.sleep(0.1)
        return self.identify(window.hwnd)

    def launch_app(self, query: str) -> WindowInfo:
        query_clean = query.strip()
        if not query_clean:
            raise ValidationError("应用名称不能为空")
        key = "".join(c for c in unicodedata.normalize("NFKC", query_clean).casefold() if c.isalnum())

        # 1. Check already-open windows first
        for win in self.list_windows():
            stem = Path(win.executable).stem.casefold()
            if key and (key == stem or key == win.program.casefold()):
                return self.activate(win.hwnd)

        # 2. Check Windows AppsFolder / App Paths
        exe_path, aumid = self._resolve_installed_app(query_clean, key)
        before_hwnds = {w.hwnd for w in self.list_windows()}

        if aumid:
            pid = self._activate_aumid(aumid)
        elif exe_path:
            proc = subprocess.Popen(
                [str(exe_path)],
                shell=False,
                cwd=exe_path.parent,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            pid = proc.pid
        else:
            raise ValidationError(f"未找到名为 {query_clean!r} 的已安装应用，请确认应用名称或先手动打开")

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            time.sleep(0.4)
            current = self.list_windows()
            for win in current:
                if win.pid == pid or (win.hwnd not in before_hwnds and (
                    (exe_path and win.executable.casefold() == str(exe_path).casefold())
                    or (aumid and win.aumid == aumid)
                )):
                    return self.activate(win.hwnd)
        raise ConflictError(f"已发出启动 {query_clean!r} 请求，但 15 秒内未检测到新顶层窗口，请调用 desktop_list_windows 核对")

    def _resolve_installed_app(self, raw_query: str, norm_key: str) -> tuple[Path | None, str]:
        import winreg

        prog = raw_query.casefold().removesuffix(".exe") + ".exe"
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{prog}") as h:
                    val, kind = winreg.QueryValueEx(h, "")
                    if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                        candidate = Path(os.path.expandvars(val.strip('"')))
                        if candidate.is_file():
                            return candidate.resolve(), ""
            except OSError:
                pass

        # Common built-in Windows executables in System32
        sys_candidate = Path(self.api.GetSystemDirectory()) / prog
        if sys_candidate.is_file():
            return sys_candidate.resolve(), ""

        self.com.CoInitialize()
        try:
            from win32com.client import Dispatch
            folder = Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
            best_score = 0
            best_match: tuple[Path | None, str] = (None, "")
            for item in folder.Items():
                try:
                    label = str(item.Name or "")
                    if not label:
                        continue
                    pkg_root = item.ExtendedProperty("System.AppUserModel.PackageInstallPath")
                    item_path = str(item.Path or "")
                    names = [label, item_path.split("_", 1)[0].split(".")[-1] if pkg_root else Path(item_path).stem]
                    norm_names = ["".join(c for c in unicodedata.normalize("NFKC", n).casefold() if c.isalnum()) for n in names]
                    score = 3 if norm_key == norm_names[0] else (2 if norm_key in norm_names else (1 if any(norm_key in n for n in norm_names) else 0))
                    if score > best_score:
                        if pkg_root and re.fullmatch(r"[\w.-]+_[a-z0-9]{13}![\w.-]+", item_path):
                            best_score = score
                            best_match = (None, item_path)
                        else:
                            target = item.ExtendedProperty("System.Link.TargetParsingPath") or item_path
                            if target and str(target).lower().endswith(".exe") and Path(target).is_file():
                                best_score = score
                                best_match = (Path(target).resolve(), "")
                except Exception:
                    continue
            return best_match
        finally:
            self.com.CoUninitialize()

    def _activate_aumid(self, aumid: str) -> int:
        self.com.CoInitialize()
        try:
            from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
            from comtypes.client import CreateObject

            class IApplicationActivationManager(IUnknown):
                _iid_ = GUID("{2E941141-7F97-4756-BA1D-9DECDE894A3D}")
                _methods_ = [
                    COMMETHOD(
                        [], HRESULT, "ActivateApplication",
                        (["in"], wt.LPCWSTR, "appUserModelId"),
                        (["in"], wt.LPCWSTR, "arguments"),
                        (["in"], wt.DWORD, "options"),
                        (["out"], ct.POINTER(wt.DWORD), "processId"),
                    ),
                ]

            mgr = CreateObject(
                GUID("{45BA127D-10A8-46EA-8AB7-56EA9078943C}"),
                interface=IApplicationActivationManager,
            )
            try:
                return int(mgr.ActivateApplication(aumid, None, 0) or 0)
            finally:
                del mgr
        finally:
            self.com.CoUninitialize()

    def tree(self, hwnd: int) -> ControlTree:
        window = self.identify(hwnd)
        if self.user.IsHungAppWindow(window.hwnd):
            raise ValidationError("目标窗口未响应（Hung）")
        self.com.CoInitialize()
        try:
            from pywinauto import Desktop
            root = Desktop(backend="uia").window(handle=window.control_hwnd).wrapper_object()
            with self._physical_pixels():
                items, complete = self._walk_uia(root, window)
                try:
                    focused = [
                        n.identity for n, ctrl in items
                        if ctrl.element_info.element.CurrentHasKeyboardFocus
                    ]
                    focus_id = focused[0] if len(focused) == 1 else ""
                except Exception:
                    focus_id = ""
                return ControlTree([n for n, _ in items], complete, focus_id)
        finally:
            self.com.CoUninitialize()

    def _walk_uia(self, root, window: WindowInfo):
        stack = [(root, "", 0)]
        found = []
        complete = True
        while stack and len(found) < MAX_NODES:
            control, parent, depth = stack.pop()
            try:
                info = control.element_info
                if info.process_id != window.pid:
                    complete = False
                    continue
                native = info.element
                blocked = str(info.class_name).casefold() in PROTECTED_SHELL_CLASSES
                protected = blocked or bool(native.CurrentIsPassword)
                role = str(info.control_type or "")[:40]
                name = "[受保护密码框]" if protected else str(info.name or "")[:120]
                runtime_id = tuple(info.runtime_id or ())
                identity = ""
                if runtime_id and not protected:
                    parts = (parent, runtime_id, info.automation_id, role, name)
                    identity = sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
                rect = info.rectangle
                actions: list[str] = []
                state: dict = {}
                value: str | None = None
                if identity and control.is_enabled():
                    if self._iface(control, "invoke") is not None:
                        actions.append("click")
                    val_iface = self._iface(control, "value")
                    if val_iface is not None and role in ("Edit", "ComboBox", "Document"):
                        raw = str(val_iface.CurrentValue or "")
                        value = raw[:300]
                        if not val_iface.CurrentIsReadOnly:
                            actions.append("set_value")
                    extra_actions, state = self._patterns(control)
                    actions.extend(extra_actions)
                node = ControlNode(
                    identity=identity,
                    parent=parent,
                    role=role,
                    name=name,
                    bounds=(rect.left, rect.top, rect.right, rect.bottom),
                    actions=tuple(actions),
                    value=value,
                    protected=protected,
                    state=state,
                )
                found.append((node, control))
                children = [] if blocked else control.children()
                if depth < 12:
                    stack.extend((item, identity, depth + 1) for item in reversed(children))
                elif children:
                    complete = False
            except Exception:
                complete = False
        return found, complete and not stack

    @staticmethod
    def _iface(control, pattern: str):
        from pywinauto.uia_defines import NoPatternInterfaceError
        try:
            return getattr(control, f"iface_{pattern}")
        except NoPatternInterfaceError:
            return None

    def _patterns(self, control):
        actions: list[str] = []
        state: dict = {}
        toggle = self._iface(control, "toggle")
        if toggle is not None:
            state["toggle"] = int(toggle.CurrentToggleState)
            actions.append("toggle")
        selection = self._iface(control, "selection_item")
        if selection is not None:
            state["selected"] = bool(selection.CurrentIsSelected)
            actions.append("select")
        expand = self._iface(control, "expand_collapse")
        if expand is not None:
            mode = int(expand.CurrentExpandCollapseState)
            if mode != 3:
                state["expanded"] = mode == 1
                actions.append("collapse" if mode == 1 else "expand")
        numeric = self._iface(control, "range_value")
        if numeric is not None and not numeric.CurrentIsReadOnly:
            state.update(
                range_value=numeric.CurrentValue,
                minimum=numeric.CurrentMinimum,
                maximum=numeric.CurrentMaximum,
            )
            actions.append("set_range")
        scroll = self._iface(control, "scroll")
        if scroll is not None and scroll.CurrentVerticallyScrollable:
            state["scroll_percent"] = scroll.CurrentVerticalScrollPercent
            actions.append("scroll")
        return actions, state

    def semantic_action(self, hwnd: int, identity: str, action: str, parameter=None) -> str:
        window = self.identify(hwnd)
        self.com.CoInitialize()
        try:
            from pywinauto import Desktop
            root = Desktop(backend="uia").window(handle=window.control_hwnd).wrapper_object()
            with self._physical_pixels():
                items, _ = self._walk_uia(root, window)
            matches = [(n, c) for n, c in items if n.identity == identity]
            if len(matches) != 1:
                return STALE
            node, control = matches[0]
            if action == "click":
                if "click" in node.actions:
                    control.iface_invoke.Invoke()
                    return DELIVERED
                if "select" in node.actions:
                    control.iface_selection_item.Select()
                    return DELIVERED
                if "toggle" in node.actions:
                    control.iface_toggle.Toggle()
                    return DELIVERED
                if "expand" in node.actions:
                    control.iface_expand_collapse.Expand()
                    return DELIVERED
                return NOT_SENT
            if action == "set_value" and "set_value" in node.actions:
                control.iface_value.SetValue(str(parameter or ""))
                return DELIVERED
            if action == "scroll" and "scroll" in node.actions:
                steps = int(parameter or 3)
                for _ in range(min(20, abs(steps))):
                    control.iface_scroll.Scroll(2, 1 if steps > 0 else 4)
                return DELIVERED
            return NOT_SENT
        finally:
            self.com.CoUninitialize()

    def capture(self, hwnd: int, *, allow_activation=True) -> tuple[Frame, bytes]:
        from io import BytesIO

        window = self.identify(hwnd)
        if self.gui.IsIconic(window.hwnd) or not self.gui.IsWindowVisible(window.hwnd):
            if not allow_activation:
                raise ConflictError("窗口不可见，低干扰模式不会激活窗口")
            window = self.activate(window.hwnd)
        target_hwnd = window.control_hwnd
        with self._physical_pixels():
            rect = self.gui.GetWindowRect(target_hwnd)
            x, y, right, bottom = rect
            desktop_size = (right - x, bottom - y)
            dpi = int(self.user.GetDpiForWindow(target_hwnd) or 96)
            if min(desktop_size) <= 0:
                raise ValidationError("目标窗口尺寸无效，无法截图")
            image = None
            awareness = self.user.GetWindowDpiAwarenessContext(target_hwnd)
            if awareness:
                with self._dpi_context(awareness):
                    lx, ly, lr, lb = self.gui.GetWindowRect(target_hwnd)
                    w, h = lr - lx, lb - ly
                    if 0 < w <= 4096 and 0 < h <= 4096:
                        image = self._try_print_window(target_hwnd, w, h)
            if image is None:
                if not allow_activation:
                    raise ConflictError("当前模式禁止激活窗口截图")
                # GPU/DirectComposition fallback: activate window and grab physical screen region
                self.activate(window.hwnd)
                rect = self.gui.GetWindowRect(target_hwnd)
                x, y, right, bottom = rect
                desktop_size = (right - x, bottom - y)
                image = self.ImageGrab.grab(bbox=rect, all_screens=True).convert("RGB")
                w, h = image.size

        delivered = image.copy()
        delivered.thumbnail((1280, 1280), self.Image.Resampling.LANCZOS)
        buf = BytesIO()
        delivered.save(buf, format="PNG")
        frame = Frame(
            origin=(x, y),
            native_size=(w, h),
            image_size=delivered.size,
            dpi=dpi,
            desktop_size=desktop_size,
        )
        return frame, buf.getvalue()

    def _try_print_window(self, hwnd: int, width: int, height: int):
        window_dc = self.gui.GetWindowDC(hwnd)
        source = self.gdi.CreateDCFromHandle(window_dc)
        target = source.CreateCompatibleDC()
        bitmap = self.gdi.CreateBitmap()
        try:
            bitmap.CreateCompatibleBitmap(source, width, height)
            old = target.SelectObject(bitmap)
            try:
                if not self.user.PrintWindow(hwnd, target.GetSafeHdc(), 2):
                    return None
                info = bitmap.GetInfo()
                if info["bmBitsPixel"] != 32:
                    return None
                image = self.Image.frombytes(
                    "RGB", (width, height), bitmap.GetBitmapBits(True),
                    "raw", "BGRX", info["bmWidthBytes"], 1,
                )
            finally:
                target.SelectObject(old)
        finally:
            if bitmap.GetHandle():
                self.gui.DeleteObject(bitmap.GetHandle())
            target.DeleteDC()
            self.gui.ReleaseDC(hwnd, window_dc)
        # Blank solid frame indicates GPU composition skipped PrintWindow
        if all(lo == hi for lo, hi in image.getextrema()):
            return None
        return image

    def restore_after_approval(self, expected: WindowInfo, terminal):
        foreground = self.foreground_hwnd()
        if foreground == expected.hwnd:
            return
        try:
            if (not foreground or foreground != terminal[0]
                    or self.process.GetWindowThreadProcessId(foreground)[1] != terminal[1]):
                raise InputNotSent("前台已切换到其他窗口")
            current = self.identify(expected.hwnd)
            if (current != expected or self.gui.IsIconic(current.hwnd)
                    or not self.gui.IsWindowEnabled(current.hwnd)
                    or self.foreground_hwnd() != foreground or self.api.GetAsyncKeyState(0x1B) & 0x8000):
                raise InputNotSent("目标窗口状态已变化")
            self.gui.SetForegroundWindow(current.hwnd)
            if self.foreground_hwnd() != current.hwnd:
                # Windows switches foreground asynchronously; wait briefly and retry once with Alt-tap fallback.
                for attempt in range(5):
                    time.sleep(0.05)
                    if self.foreground_hwnd() == current.hwnd:
                        break
                    if attempt == 1:
                        try:
                            self.user.keybd_event(0x12, 0, 0, 0)
                            self.user.keybd_event(0x12, 0, 2, 0)
                            self.gui.SetForegroundWindow(current.hwnd)
                        except Exception:
                            pass
            self._ensure_foreground(current.hwnd)
        except InputNotSent:
            raise
        except Exception as error:
            raise InputNotSent("无法恢复审批前的目标窗口") from error

    def _ensure_foreground(self, hwnd: int) -> WindowInfo:
        if self.api.GetAsyncKeyState(0x1B) & 0x8000:
            raise InputNotSent("检测到用户按下 Esc，已中止桌面输入")
        window = self.identify(hwnd)
        fg = self.foreground_hwnd()
        if fg != window.hwnd:
            # Accept an active modal dialog belonging to the exact same process (e.g. Color Picker / Save dialog).
            same_proc = False
            if fg:
                try:
                    same_proc = self.identify(fg).process_identity == window.process_identity
                except Exception:
                    same_proc = False
            if not same_proc:
                raise InputNotSent(f"目标窗口 {window.program} 未在前台")
        return window

    def _send_inputs(self, events: list[Input]) -> None:
        if not events:
            return
        sent = self.user.SendInput(len(events), (Input * len(events))(*events), ct.sizeof(Input))
        if sent == 0:
            raise InputNotSent("Windows 未接受输入事件")
        if sent != len(events):
            raise ConflictError(f"Windows SendInput 仅发送了 {sent}/{len(events)} 个输入事件（可能遇到高权限窗口 UIPI 限制）")

    def _mouse_move_event(self, sx: int, sy: int) -> Input:
        left, top, w, h = (self.api.GetSystemMetrics(i) for i in (76, 77, 78, 79))
        if w <= 0 or h <= 0 or not (left <= sx < left + w and top <= sy < top + h):
            raise ValidationError(f"屏幕坐标 ({sx}, {sy}) 超出虚拟桌面范围")
        nx = ((sx - left) * 65536 + 32768) // w
        ny = ((sy - top) * 65536 + 32768) // h
        return Input(0, InputPayload(mouse=MouseInput(nx, ny, 0, 0xC001, 0, 0)))

    def mouse_action(
        self,
        hwnd: int,
        sx: int,
        sy: int,
        *,
        button: str = "left",
        clicks: int = 1,
        drag_to: tuple[int, int] | None = None,
    ) -> None:
        self._ensure_foreground(hwnd)
        with self._physical_pixels():
            events = [self._mouse_move_event(sx, sy)]
            if drag_to is not None:
                events.append(Input(0, InputPayload(mouse=MouseInput(0, 0, 0, 0x0002, 0, 0))))
                ex, ey = drag_to
                for i in range(1, 25):
                    px = round(sx + (ex - sx) * i / 24)
                    py = round(sy + (ey - sy) * i / 24)
                    events.append(self._mouse_move_event(px, py))
                events.append(Input(0, InputPayload(mouse=MouseInput(0, 0, 0, 0x0004, 0, 0))))
            else:
                down_flag, up_flag = {
                    "left": (0x0002, 0x0004),
                    "right": (0x0008, 0x0010),
                    "middle": (0x0020, 0x0040),
                }.get(button, (0x0002, 0x0004))
                for _ in range(max(1, min(3, clicks))):
                    events.append(Input(0, InputPayload(mouse=MouseInput(0, 0, 0, down_flag, 0, 0))))
                    events.append(Input(0, InputPayload(mouse=MouseInput(0, 0, 0, up_flag, 0, 0))))
            self._send_inputs(events)

    def mouse_scroll(self, hwnd: int, sx: int, sy: int, delta_steps: int) -> None:
        self._ensure_foreground(hwnd)
        with self._physical_pixels():
            events = [
                self._mouse_move_event(sx, sy),
                Input(0, InputPayload(mouse=MouseInput(0, 0, 120 * int(delta_steps), 0x0800, 0, 0))),
            ]
            self._send_inputs(events)

    def send_keys(self, hwnd: int, keys: list[str]) -> None:
        if not keys or len(keys) > 4:
            raise ValidationError("keys 需提供 1 到 4 个按键名称")
        codes: list[int] = []
        for k in keys:
            name = str(k).strip().upper()
            if name not in VK_CODES:
                raise ValidationError(f"不支持的按键名：{k!r}，可选：{sorted(VK_CODES)[:25]}...")
            codes.append(VK_CODES[name])
        self._ensure_foreground(hwnd)
        events: list[Input] = []
        for code in codes:
            ext = 1 if code in EXTENDED_VKS else 0
            events.append(Input(1, InputPayload(key=KeyInput(code, 0, ext, 0, 0))))
        for code in reversed(codes):
            ext = 1 if code in EXTENDED_VKS else 0
            events.append(Input(1, InputPayload(key=KeyInput(code, 0, 2 | ext, 0, 0))))
        self._send_inputs(events)

    def send_text(self, hwnd: int, text: str, *, clear: bool = False, press_enter: bool = False) -> None:
        if not isinstance(text, str) or len(text) > 4000:
            raise ValidationError("text 长度需在 4000 字符以内")
        self._ensure_foreground(hwnd)
        started = False
        try:
            if clear:
                self.send_keys(hwnd, ["CTRL", "A"])
                started = True
                time.sleep(0.04)
                self.send_keys(hwnd, ["BACKSPACE"])
                time.sleep(0.04)
            if text:
                events: list[Input] = []
                for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
                    if ch == "\n":
                        events.append(Input(1, InputPayload(key=KeyInput(0x0D, 0, 0, 0, 0))))
                        events.append(Input(1, InputPayload(key=KeyInput(0x0D, 0, 2, 0, 0))))
                    else:
                        raw = ch.encode("utf-16-le")
                        for i in range(0, len(raw), 2):
                            unit = int.from_bytes(raw[i:i + 2], "little")
                            events.append(Input(1, InputPayload(key=KeyInput(0, unit, 4, 0, 0))))
                            events.append(Input(1, InputPayload(key=KeyInput(0, unit, 6, 0, 0))))
                self._ensure_foreground(hwnd)
                self._send_inputs(events)
                started = True
            if press_enter:
                time.sleep(0.04)
                self.send_keys(hwnd, ["ENTER"])
        except InputNotSent as error:
            if started:
                raise ConflictError("文本输入部分完成，需核实") from error
            raise


_WORKER_METHODS = frozenset({
    "identify", "list_windows", "foreground_hwnd", "activate",
    "launch_app", "tree", "semantic_action", "capture",
})


def _worker_loop(pipe):
    def watch_parent():
        parent = mp.parent_process()
        if parent is not None:
            parent.join()
            os._exit(1)

    Thread(target=watch_parent, daemon=True).start()
    try:
        driver = WindowsDriver()
    except Exception as exc:
        err = exc if isinstance(exc, AppError) else ConflictError(f"桌面驱动初始化失败（{type(exc).__name__}: {exc}）")
        try:
            pipe.recv()
            pipe.send((False, err))
        except Exception:
            pass
        return
    while True:
        try:
            method, args, kwargs = pipe.recv()
        except EOFError:
            return
        if method not in _WORKER_METHODS:
            return
        try:
            res = getattr(driver, method)(*args, **kwargs)
        except AppError as exc:
            pipe.send((False, exc))
        except Exception as exc:
            pipe.send((False, ConflictError(f"桌面驱动 {method} 异常（{type(exc).__name__}: {exc}）")))
        else:
            pipe.send((True, res))


class IsolatedWindowsDriver(WindowsDriver):
    """Runs potentially blocking UIA / COM / PrintWindow calls in a watchdog subprocess.

    Foreground `SendInput` stays in the server process so terminating a hung UIA
    worker can never strand a half-pressed mouse button or modifier key.
    """

    def __init__(self):
        super().__init__()
        self._lock = Lock()
        self._proc = None
        self._pipe = None
        self._executor: ThreadPoolExecutor | None = None

    def _stop(self):
        if self._proc is not None:
            try:
                self._pipe.close()
            except Exception:
                pass
            if self._proc.is_alive():
                self._proc.terminate()
            self._proc.join(2)
            self._proc.close()
            self._proc = None
            self._pipe = None
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def close(self):
        with self._lock:
            self._stop()

    def _rpc(self, method: str, *args, timeout: float = 8.0, **kwargs):
        with self._lock:
            if self._proc is None or not self._proc.is_alive():
                self._stop()
                ctx = mp.get_context("spawn")
                self._pipe, child = ctx.Pipe()
                proc = ctx.Process(target=_worker_loop, args=(child,), daemon=True)
                proc.start()
                child.close()
                self._proc = proc
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop-rpc")
                timeout += 4.0
            pipe = self._pipe
            assert self._executor is not None

            def transfer():
                pipe.send((method, args, kwargs))
                return pipe.recv()

            fut = self._executor.submit(transfer)
            try:
                ok, value = fut.result(timeout=timeout)
            except (TimeoutError, FutureTimeoutError) as exc:
                self._stop()
                raise ConflictError(f"桌面操作 {method} 超时，已重置工作进程") from exc
            except Exception as exc:
                self._stop()
                raise ConflictError(f"桌面操作 {method} 通信失败：{type(exc).__name__}，已重置工作进程") from exc
            if not ok:
                raise value
            return value

    def identify(self, hwnd: int) -> WindowInfo:
        return self._rpc("identify", hwnd, timeout=3.0)

    def list_windows(self) -> list[WindowInfo]:
        return self._rpc("list_windows", timeout=5.0)

    def activate(self, hwnd: int) -> WindowInfo:
        return self._rpc("activate", hwnd, timeout=4.0)

    def launch_app(self, query: str) -> WindowInfo:
        return self._rpc("launch_app", query, timeout=20.0)

    def tree(self, hwnd: int) -> ControlTree:
        return self._rpc("tree", hwnd, timeout=8.0)

    def semantic_action(self, hwnd: int, identity: str, action: str, parameter=None) -> str:
        return self._rpc("semantic_action", hwnd, identity, action, parameter, timeout=6.0)

    def capture(self, hwnd: int, *, allow_activation=True) -> tuple[Frame, bytes]:
        return self._rpc("capture", hwnd, timeout=8.0, allow_activation=allow_activation)

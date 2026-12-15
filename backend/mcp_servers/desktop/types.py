"""Coordinate frames, window bindings, and control tree models for Desktop MCP."""
from __future__ import annotations

from dataclasses import dataclass
from math import floor, isfinite
from pathlib import PureWindowsPath

from core.errors import ValidationError


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    started: int
    executable: str
    window_class: str
    title: str
    aumid: str = ""
    child_hwnd: int = 0
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)

    @property
    def control_hwnd(self) -> int:
        return self.child_hwnd or self.hwnd

    @property
    def program(self) -> str:
        return PureWindowsPath(self.executable).name

    @property
    def process_identity(self) -> tuple[int, int, str]:
        return (self.pid, self.started, self.executable.casefold())

    def to_summary(self, *, active: bool = False) -> dict:
        return {
            "hwnd": hex(self.hwnd),
            "program": self.program,
            "title": self.title,
            "pid": self.pid,
            "bounds": list(self.bounds),
            "active": active,
        }


@dataclass(frozen=True)
class Frame:
    """Bidirectional mapping between downscaled screenshot pixels and physical desktop pixels."""

    origin: tuple[int, int]
    native_size: tuple[int, int]
    image_size: tuple[int, int]
    dpi: int
    desktop_size: tuple[int, int] | None = None

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        width, height = self.image_size
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v) for v in (x, y)):
            raise ValidationError("截图坐标必须是有限数字")
        if not (0 <= x < width and 0 <= y < height):
            raise ValidationError(f"坐标 ({x}, {y}) 超出当前截图尺寸 {width}×{height}")
        dw, dh = self.desktop_size or self.native_size
        return (
            self.origin[0] + floor(x * dw / width),
            self.origin[1] + floor(y * dh / height),
        )

    def to_image_point(self, sx: float, sy: float) -> tuple[int, int]:
        width, height = self.image_size
        dw, dh = self.desktop_size or self.native_size
        if dw <= 0 or dh <= 0:
            return (0, 0)
        ix = round((sx - self.origin[0]) * width / dw)
        iy = round((sy - self.origin[1]) * height / dh)
        return (max(0, min(width - 1, ix)), max(0, min(height - 1, iy)))

    def to_image_center(self, bounds: tuple[int, int, int, int] | list[int]) -> list[int] | None:
        left, top, right, bottom = bounds
        if right <= left or bottom <= top:
            return None
        dw, dh = self.desktop_size or self.native_size
        cx = (left + right) / 2
        cy = (top + bottom) / 2
        if not (self.origin[0] <= cx <= self.origin[0] + dw and self.origin[1] <= cy <= self.origin[1] + dh):
            return None
        ix, iy = self.to_image_point(cx, cy)
        return [ix, iy]


@dataclass(frozen=True)
class ControlNode:
    identity: str
    parent: str
    role: str
    name: str
    bounds: tuple[int, int, int, int]
    actions: tuple[str, ...]
    value: str | None = None
    protected: bool = False
    state: dict | None = None


@dataclass(frozen=True)
class ControlTree:
    nodes: list[ControlNode]
    complete: bool
    focused: str | None = ""

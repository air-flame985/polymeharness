"""Standard MCP server exposing clean, orthogonal Windows Computer Use tools."""
from __future__ import annotations

from typing import Any

from harness.mcp.server import MCPServer
from mcp_servers.desktop.session import DesktopSession


def create_desktop_mcp_server(session: DesktopSession | None = None) -> MCPServer:
    desk = session or DesktopSession()
    server = MCPServer("polyme-desktop", version="2.0.0")
    server.on_close(desk.close)

    def checked(handler):
        return lambda **arguments: desk.checked_action(handler, **arguments)

    server.add_tool(
        name="desktop_list_windows",
        description="列出当前桌面所有可操作的可见窗口（句柄 hwnd、程序名、标题、坐标及焦点状态）。",
        input_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        handler=desk.list_windows,
        annotations={
            "title": "列出桌面窗口",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )

    server.add_tool(
        name="desktop_focus_window",
        description="申请本轮应用权限。请提供准确程序名，多窗口时加 hwnd。默认 assist 不抢占，启动应用或使用键鼠必须申请 takeover。",
        input_schema={
            "type": "object",
            "properties": {
                "hwnd": {"type": "string", "description": "窗口句柄十六进制字符串，如 '0x12345'"},
                "app": {"type": "string", "maxLength": 120, "description": "准确程序名，如 'notepad' 或 'Calculator'"},
                "interaction": {"type": "string", "enum": ["observe", "assist", "takeover"], "default": "assist"},
                "launch": {"type": "boolean", "default": False, "description": "未找到运行中窗口时是否启动已安装应用"},
            },
            "required": ["app"],
            "additionalProperties": False,
        },
        handler=desk.focus_window,
        annotations={
            "title": "切换或启动桌面窗口",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )

    server.add_tool(
        name="desktop_snapshot",
        description=(
            "观察目标窗口（默认当前绑定窗口，也可传 hwnd 或 app）。"
            "auto 优先读取控件，缺乏可操作控件时才截图。默认 mode='tree'（优先返回 UIA 控件树及稳定引用 e1, e2...，极快、低 Token 且兼容纯文本模型）；"
            "若遇到画布、自绘界面、控件过少或需核对视觉布局，再按需传 mode='screenshot' 或 'hybrid'（控件树+截图，控件 center 自动对齐截图坐标）。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "hwnd": {"type": "string", "description": "可选：切换并观察指定窗口句柄"},
                "app": {"type": "string", "maxLength": 120, "description": "可选：切换并观察匹配该名称的窗口"},
                "mode": {"type": "string", "enum": ["auto", "tree", "hybrid", "screenshot"], "default": "tree"},
                "roles": {"type": "array", "items": {"type": "string"}, "description": "按控件角色过滤，如 ['Button', 'Edit']"},
                "name_contains": {"type": "string", "maxLength": 100, "description": "按控件名称或值子串过滤"},
                "actionable_only": {"type": "boolean", "default": False, "description": "仅保留可交互或有标签的控件"},
                "max_nodes": {"type": "integer", "minimum": 1, "maximum": 300, "default": 120},
            },
            "additionalProperties": False,
        },
        handler=desk.snapshot,
        annotations={
            "title": "观察窗口控件树与截图",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )

    server.add_tool(
        name="desktop_click",
        description=(
            "点击或拖拽目标窗口中的元素。优先传 desktop_snapshot 返回的控件引用 ref（如 'e4'，优先走无闪烁 UIA 调用，前台接管模式下才可降级到该控件中心的鼠标点击）；"
            "画布或无控件区域可传截图坐标 x, y。支持左/右/中键、双击及拖拽 drag_to=[x2, y2]。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "snapshot_id": {"type": "string", "description": "必填，使用最新观察或动作返回的 snapshot_id"},
                "expect_name": {"type": "string", "description": "验证操作后控件树中存在此名称，不证明外部业务成功"},
                "ref": {"type": "string", "description": "快照中的控件编号，如 'e3'"},
                "x": {"type": "number", "description": "截图像素横坐标"},
                "y": {"type": "number", "description": "截图像素纵坐标"},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                "drag_to": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 2,
                    "maxItems": 2,
                    "description": "可选：拖拽终点的截图像素坐标 [x2, y2]",
                },
            },
            "additionalProperties": False,
        },
        handler=checked(desk.click),
        annotations={
            "title": "点击或拖拽桌面目标",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )

    server.add_tool(
        name="desktop_type",
        description="向指定控件 ref（优先走 UIA SetValue，前台接管模式下才可聚焦并输入）或当前键盘焦点输入文本（支持中英文与多行），可选先清空 clear=true 及回车提交 press_enter=true。",
        input_schema={
            "type": "object",
            "properties": {
                "snapshot_id": {"type": "string", "description": "必填，使用最新观察或动作返回的 snapshot_id"},
                "expect_name": {"type": "string", "description": "验证操作后控件树中存在此名称，不证明外部业务成功"},
                "text": {"type": "string", "maxLength": 4000, "description": "要输入的文本内容"},
                "ref": {"type": "string", "description": "可选：目标输入框的控件引用，如 'e2'"},
                "clear": {"type": "boolean", "default": False, "description": "输入前是否清空原有内容"},
                "press_enter": {"type": "boolean", "default": False, "description": "输入后是否按下回车键"},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
        handler=checked(desk.type_text),
        annotations={
            "title": "向桌面窗口输入文本",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )

    server.add_tool(
        name="desktop_key",
        description="向当前绑定窗口发送按键或组合快捷键，如 ['ENTER']、['CTRL', 'C']、['ALT', 'F4']、['F5']。",
        input_schema={
            "type": "object",
            "properties": {
                "snapshot_id": {"type": "string", "description": "必填，使用最新观察或动作返回的 snapshot_id"},
                "expect_name": {"type": "string", "description": "验证操作后控件树中存在此名称，不证明外部业务成功"},
                "keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 4,
                    "description": "按键序列，修饰键在前，如 ['CTRL', 'Z'] 或 ['TAB']",
                },
            },
            "required": ["keys"],
            "additionalProperties": False,
        },
        handler=checked(desk.press_key),
        annotations={
            "title": "发送桌面快捷键",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )

    server.add_tool(
        name="desktop_scroll",
        description="在目标控件 ref、截图坐标 (x, y) 或当前窗口中心向上/向下滚动。",
        input_schema={
            "type": "object",
            "properties": {
                "snapshot_id": {"type": "string", "description": "必填，使用最新观察或动作返回的 snapshot_id"},
                "expect_name": {"type": "string", "description": "验证操作后控件树中存在此名称，不证明外部业务成功"},
                "direction": {"type": "string", "enum": ["up", "down"], "default": "down"},
                "amount": {"type": "integer", "minimum": 1, "maximum": 15, "default": 3},
                "ref": {"type": "string", "description": "可选：可滚动容器的控件引用"},
                "x": {"type": "number", "description": "可选：滚动位置的截图横坐标"},
                "y": {"type": "number", "description": "可选：滚动位置的截图纵坐标"},
            },
            "additionalProperties": False,
        },
        handler=checked(desk.scroll),
        annotations={
            "title": "滚动桌面视图",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )

    server.add_tool(
        name="desktop_run_steps",
        description=(
            "在一次调用与一次审批内按顺序执行 1 到 10 个连续桌面动作（click / type / key / scroll / wait），适合填表、连续按键等无需中途判断的场景。"
            "执行前会整体校验参数；步间会自动检测新弹窗或后续控件失效（防 TOCTOU），一旦漂移立即中止并返回已完成进度与合并增量 diff；"
            "默认结束后自动附带相对整批开始前的控件树增量 diff，也可传 snapshot_after='hybrid'/'screenshot' 拿最新截图。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "snapshot_id": {"type": "string", "description": "必填，使用最新观察或动作返回的 snapshot_id"},
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["click", "type", "key", "scroll", "wait"]},
                            "ref": {"type": "string"},
                            "x": {"type": "number"},
                            "y": {"type": "number"},
                            "button": {"type": "string", "enum": ["left", "right", "middle"]},
                            "clicks": {"type": "integer", "minimum": 1, "maximum": 3},
                            "drag_to": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                            "text": {"type": "string", "maxLength": 4000},
                            "clear": {"type": "boolean"},
                            "press_enter": {"type": "boolean"},
                            "keys": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4},
                            "direction": {"type": "string", "enum": ["up", "down"]},
                            "amount": {"type": "integer", "minimum": 1, "maximum": 15},
                            "duration_ms": {"type": "integer", "minimum": 10, "maximum": 3000},
                        },
                        "required": ["action"],
                        "additionalProperties": False,
                    },
                },
                "snapshot_after": {
                    "type": "string",
                    "enum": ["none", "tree", "hybrid", "screenshot"],
                    "default": "none",
                    "description": "全部步骤结束后是否顺带返回一次最新快照",
                },
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
        handler=checked(desk.run_steps),
        annotations={
            "title": "批量执行连续桌面动作",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    )

    return server

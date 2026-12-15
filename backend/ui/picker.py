"""Hand-drawn non-fullscreen prompt_toolkit pickers with erase_when_done."""
from __future__ import annotations

from typing import Any

from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style

from harness import events as ev
from harness.events import SessionEvent
from ui.render import print_approval_preview

_PICKER_STYLE = Style.from_dict({
    "question": "#fbbf24 bold",
    "rail": "#475569",
    "label-current": "bg:#1e293b #38bdf8 bold",
    "label": "#e2e8f0",
    "index-current": "bg:#1e293b #38bdf8 bold",
    "index": "#64748b",
    "desc": "#94a3b8",
    "warn": "#fbbf24 bold",
    "footer": "#64748b",
})


class ListPicker:
    """Inline single-select picker that cleans up after itself on exit."""

    def __init__(
        self,
        question: str,
        options: list[tuple[Any, str, list[tuple[str, str]] | None]],
        *,
        header: list[tuple[str, str]] | None = None,
        initial_cursor: int = 0,
        footer: str = "  ↑↓ 选择 · 数字键直选 · Enter 确认 · Esc 取消",
    ):
        self.question = question
        self.options = options
        self.header = header
        self.cursor = max(0, min(initial_cursor, len(options) - 1)) if options else 0
        self.footer = footer
        self.result: Any = None
        self.app = self._build_app()

    def _render_question(self):
        return FormattedText([("class:question", f"  {self.question}")])

    def _render_header(self):
        return FormattedText(self.header or [])

    def _render_options(self):
        lines: list[tuple[str, str]] = []
        for i, (_value, label, desc) in enumerate(self.options):
            is_cursor = i == self.cursor
            pointer = "❯" if is_cursor else " "
            cls = "class:label-current" if is_cursor else "class:label"
            idx_cls = "class:index-current" if is_cursor else "class:index"
            lines.append(("class:rail", "  │ "))
            lines.append((idx_cls, f" {pointer} {i + 1}. "))
            lines.append((cls, f"{label} "))
            lines.append(("", "\n"))
            if desc:
                lines.append(("class:rail", "  │ "))
                lines.append(("", "       "))
                lines.extend(desc)
                lines.append(("", "\n"))
        return FormattedText(lines)

    def _render_footer(self):
        return FormattedText([("class:footer", self.footer)])

    def _move(self, delta: int) -> None:
        if self.options:
            self.cursor = (self.cursor + delta) % len(self.options)

    def _build_app(self) -> Application:
        kb = KeyBindings()

        @kb.add("up")
        @kb.add("k")
        def _(event):
            self._move(-1)

        @kb.add("down")
        @kb.add("j")
        def _(event):
            self._move(1)

        for digit in range(1, 10):
            def _make_digit_handler(idx: int):
                def _select(event):
                    if idx < len(self.options):
                        self.cursor = idx
                        self.result = self.options[idx][0]
                        self.app.exit()
                return _select

            kb.add(str(digit))(_make_digit_handler(digit - 1))

        @kb.add("enter")
        def _(event):
            if self.options:
                self.result = self.options[self.cursor][0]
            self.app.exit()

        @kb.add("escape")
        @kb.add("c-c")
        def _(event):
            self.result = None
            self.app.exit()

        windows = [
            Window(
                FormattedTextControl(self._render_question),
                wrap_lines=True,
                dont_extend_height=True,
                always_hide_cursor=True,
            ),
            Window(
                FormattedTextControl(self._render_options),
                dont_extend_height=True,
                always_hide_cursor=True,
            ),
            Window(
                FormattedTextControl(self._render_footer),
                height=1,
                always_hide_cursor=True,
            ),
        ]
        if self.header:
            windows.insert(
                1,
                Window(
                    FormattedTextControl(self._render_header),
                    dont_extend_height=True,
                    always_hide_cursor=True,
                ),
            )
        return Application(
            layout=Layout(HSplit(windows)),
            key_bindings=kb,
            style=_PICKER_STYLE,
            full_screen=False,
            mouse_support=False,
            erase_when_done=True,
        )

    async def run(self) -> Any:
        await self.app.run_async()
        return self.result


async def prompt_approval(approval_event: SessionEvent) -> str:
    """Display the approval card and prompt for one-time decision: approve / approve_session / deny / defer."""
    print_approval_preview(approval_event)
    name = str(approval_event.data.get("name", ""))
    suggested = approval_event.data.get("suggested_grant")
    options = [
        ("approve", "批准本次执行", [("class:desc", "提交一次性审批并立即执行该工具")]),
    ]
    if isinstance(suggested, dict) and suggested.get("label"):
        options.append((
            "approve_session",
            "批准，并记住同类（本会话生效）",
            [("class:desc", str(suggested["label"]))],
        ))
    options.extend([
        ("deny", "拒绝本次调用", [("class:desc", "不执行该工具，把拒绝结果告知模型")]),
        ("defer", "暂不处理（保留待审批）", [("class:desc", "挂起待审批状态，稍后可输入 /approve 处理")]),
    ])
    deny_index = 2 if (isinstance(suggested, dict) and suggested.get("label")) else 1
    keys_hint = "1/2/3/4" if len(options) == 4 else "1/2/3"
    async with in_terminal():
        choice = await ListPicker(
            f"[审批 #{approval_event.seq}] 是否允许执行 {name}？",
            options,
            initial_cursor=deny_index if approval_event.data.get("local_root") else 0,
            footer=f"  ↑↓ 选择 · {keys_hint} 直选 · Enter 确认 · Esc 暂不处理",
        ).run()
    return choice or "defer"


async def prompt_session_choice(sessions: list[Any]) -> str | None:
    """Pick a historical session to resume."""
    options = []
    for row in sessions:
        title = " ".join((row.title or "（无标题）").split())
        if len(title) > 52:
            title = title[:52] + "…"
        label = f"{row.id[:8]}  {title}"
        desc = [("class:desc", f"状态: {row.status} · 模式: {row.preset}")]
        options.append((row.id, label, desc))
    async with in_terminal():
        return await ListPicker("选择要恢复的会话：", options).run()


async def prompt_fork_point(log: list[SessionEvent]) -> int | None:
    """Pick a historical turn boundary sequence number to fork from."""
    points: list[tuple[int, str, list[tuple[str, str]]]] = []
    last_user = ""
    for event in log:
        if event.type == ev.USER_MESSAGE:
            last_user = " ".join(str(event.data.get("content", "")).split())
        elif event.type == ev.TURN_END:
            summary = last_user[:54] + ("…" if len(last_user) > 54 else "")
            outcome = str(event.data.get("outcome", "complete"))
            points.append((
                event.seq,
                f"#{event.seq}  {summary or '（回合结束）'}",
                [("class:desc", f"结果: {outcome}")],
            ))
    if not points:
        return None
    points.reverse()
    async with in_terminal():
        return await ListPicker("选择要分叉的历史节点（最新在前）：", points).run()

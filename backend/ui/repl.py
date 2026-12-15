"""Persistent bottom-docked interactive REPL for Polyme Harness.

Preserves the harness's core invariants:
- Every event is durably persisted to SQLite *before* it reaches the terminal.
- Approvals use the exact same atomic SQLite `claim_approval` transaction.
- Background subagent completions are persisted as `subagent/end`, derived from
  the log, and delivered via `system/notification` + `turn/start(trigger=system)`
  only when the parent session is idle and has no pending approval.
"""
from __future__ import annotations

import asyncio
import os
import time
from html import escape as html_escape

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout.containers import ConditionalContainer, Float, FloatContainer, HSplit, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from rich.markup import escape

from core.errors import AppError, ConflictError
from harness import events as ev, resume_turn, run_system_turn, run_turn
from harness.attachments import AttachmentStore, MAX_IMAGES
from harness.loop import interrupt
from harness.loop.jobs import format_subagent_notification, pending_subagent_notifications
from harness.session import manager
from ui.clipboard import read_clipboard
from ui.commands import COMMANDS, ReplState
from ui.picker import prompt_approval
from ui.render import (
    console,
    latest_turn_marker,
    print_assistant_markdown,
    print_thinking,
    print_user_echo,
    print_welcome_banner,
    render_event,
    replay_events,
    user_echo_text,
)

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_REPL_STYLE = Style.from_dict({
    "divider": "#334155",
    "prompt": "#38bdf8 bold",
    "spinner": "#38bdf8 bold",
    "work-label": "#e2e8f0 bold",
    "muted": "#64748b",
    "mode-auto": "#34d399 bold",
    "mode-manual": "#fbbf24 bold",
    "badge-mcp": "#38bdf8",
    "badge-agent": "#818cf8 bold",
    "badge-img": "#818cf8 bold",
    "todo-header": "#94a3b8 bold",
    "todo-done": "#34d399",
    "todo-done-text": "#64748b strike",
    "todo-active": "#fbbf24 bold",
    "todo-active-text": "#f8fafc bold",
    "todo-pending": "#64748b",
    "completion-menu": "bg:#0f172a #cbd5e1",
    "completion-menu.completion": "bg:#0f172a #cbd5e1",
    "completion-menu.completion.current": "bg:#1e3a5f #38bdf8 bold",
    "completion-menu.meta.completion": "bg:#0f172a #64748b",
    "completion-menu.meta.completion.current": "bg:#1e3a5f #93c5fd",
    "scrollbar.background": "bg:#0f172a",
    "scrollbar.button": "bg:#334155",
})

_TODO_TEMPLATES = {
    "completed": "  <todo-done>✔</todo-done> <todo-done-text>{s}</todo-done-text>",
    "in_progress": "  <todo-active>▶</todo-active> <todo-active-text>{s}</todo-active-text>",
    "pending": "  <todo-pending>○ {s}</todo-pending>",
}


class SlashCompleter(Completer):
    """Autocomplete slash commands and common sub-arguments as you type."""

    def __init__(self, state: ReplState):
        self.state = state

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/"):
            return

        if " " not in text:
            prefix = text[1:].lower()
            for name, cmd in COMMANDS.items():
                if name.startswith(prefix):
                    yield Completion(
                        name,
                        start_position=-len(prefix),
                        display=f"/{name}",
                        display_meta=cmd.description,
                    )
            return

        cmd_name, _, rest = text[1:].partition(" ")
        if cmd_name == "mode":
            token = rest.strip().lower()
            for choice, meta in (("manual", "人工逐次确认"), ("auto", "隔离模型自动审查")):
                if choice.startswith(token):
                    yield Completion(choice, start_position=-len(token), display_meta=meta)
        elif cmd_name == "new":
            token = rest.strip().lower()
            for preset, meta in (
                ("standard", "标准模式（含全量工具与 MCP 模块）"),
                ("minimal", "精简模式"),
                ("deepresearch", "深度调研模式（RL 冻结语料环境）"),
            ):
                if preset.startswith(token):
                    yield Completion(preset, start_position=-len(token), display_meta=meta)
        elif cmd_name == "jobs":
            parts = rest.split()
            if not parts or (len(parts) == 1 and not rest.endswith(" ")):
                token = parts[0] if parts else ""
                if "kill".startswith(token):
                    yield Completion("kill", start_position=-len(token), display_meta="终止指定后台子代理")
            elif parts[0] == "kill":
                token = "" if rest.endswith(" ") else parts[-1]
                for job in self.state.jobs.running():
                    if job.job_id.startswith(token):
                        yield Completion(
                            job.job_id,
                            start_position=-len(token),
                            display_meta=f"{job.agent}: {job.task[:40]}",
                        )


def _terminal_identity():
    if os.name != "nt":
        return None
    try:
        import pywintypes
        import win32gui
        import win32process
    except ImportError:
        return None
    try:
        hwnd = win32gui.GetForegroundWindow()
        if win32gui.GetClassName(hwnd) not in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"):
            return None
        return hwnd, win32process.GetWindowThreadProcessId(hwnd)[1]
    except (pywintypes.error, OSError, RuntimeError):
        return None


class HarnessRepl:
    """Bottom-docked interactive prompt with live spinner, todo list, and status bar."""

    def __init__(self, state: ReplState):
        self.state = state
        self._task: asyncio.Task | None = None
        self._working = False
        self._work_label = "Working…"
        self._work_start = 0.0
        self._frame = 0
        self._terminal = None
        self._interrupt_requested = False
        self._force_requested = False
        self._next_inputs = []
        self._images: list[bytes] = []
        self._buffer = Buffer(
            multiline=False,
            history=InMemoryHistory(),
            completer=SlashCompleter(state),
            complete_while_typing=True,
        )
        self.app = self._build_app()

    @property
    def is_idle(self) -> bool:
        return self._task is None

    def _set_working(self, active: bool, label: str = "Working…") -> None:
        if active and not self._working:
            self._work_start = time.monotonic()
        self._working = active
        self._work_label = label
        self.app.invalidate()

    def _prompt_prefix(self, line_number, wrap_count):
        return HTML("<prompt>❯ </prompt>")

    def _working_line(self):
        frame = _SPINNER[self._frame % len(_SPINNER)]
        elapsed = int(time.monotonic() - self._work_start)
        hint = "正在中断…" if self._interrupt_requested else "Enter 补充指令 · Esc 停止"
        return HTML(
            f"  <spinner>{frame}</spinner> <work-label>{html_escape(self._work_label)}</work-label>"
            f"<muted>  {elapsed}s  ·  {hint}</muted>"
        )

    def _todo_lines(self):
        todos = self.state.todos
        if not todos:
            return HTML("")
        done_count = sum(1 for item in todos if item.get("status") == "completed")
        rows = [f"  <todo-header>Tasks ({done_count}/{len(todos)})</todo-header>"]
        rows.extend(
            _TODO_TEMPLATES.get(item.get("status", "pending"), _TODO_TEMPLATES["pending"]).format(
                s=html_escape(str(item.get("content", "")))
            )
            for item in todos
        )
        return HTML("\n".join(rows))

    def _status_line(self):
        mode = self.state.approval_mode
        mode_tag = "mode-auto" if mode == "auto" else "mode-manual"
        preset = html_escape(self.state.preset)
        sid = html_escape(self.state.session_id[:8])
        line = (
            f"  <{mode_tag}>● {html_escape(mode.upper())}</{mode_tag}>"
            f"<muted>  Shift+Tab  │  {preset}  ·  #{sid}</muted>"
        )
        mcp_info = self.state.mcp_summary()
        if mcp_info:
            line += f"<muted>  ·  </muted><badge-mcp>MCP {html_escape(mcp_info)}</badge-mcp>"
        bg_count = len(self.state.jobs.running())
        if bg_count:
            line += f"<muted>  ·  </muted><badge-agent>{bg_count} bg</badge-agent>"
        return HTML(line)

    def _divider(self):
        return Window(height=1, char="─", style="class:divider")

    def _build_app(self) -> Application:
        body = HSplit([
            ConditionalContainer(
                Window(FormattedTextControl(self._working_line), height=1),
                filter=Condition(lambda: self._working),
            ),
            ConditionalContainer(
                Window(
                    FormattedTextControl(self._todo_lines),
                    height=Dimension(min=0),
                    dont_extend_height=True,
                ),
                filter=Condition(lambda: bool(self.state.todos)),
            ),
            self._divider(),
            ConditionalContainer(
                Window(FormattedTextControl(self._image_line), height=1),
                filter=Condition(lambda: bool(self._images)),
            ),
            Window(
                BufferControl(buffer=self._buffer),
                get_line_prefix=self._prompt_prefix,
                height=Dimension(min=1),
                wrap_lines=True,
                dont_extend_height=True,
            ),
            self._divider(),
            Window(FormattedTextControl(self._status_line), height=1),
        ])
        layout = Layout(
            FloatContainer(
                content=body,
                floats=[
                    Float(
                        xcursor=True,
                        ycursor=True,
                        content=CompletionsMenu(max_height=8, scroll_offset=1),
                    )
                ],
            )
        )
        return Application(layout=layout, key_bindings=self._build_key_bindings(), style=_REPL_STYLE)

    def _request_interrupt(self, *, allow_force_cancel: bool = False) -> None:
        if self._task is None:
            return
        if not self._interrupt_requested:
            self._interrupt_requested = True
            reached = interrupt.request(self.state.session_id)
            self.state.hctx.tools.revoke_desktop()
            if not reached and allow_force_cancel:
                self._task.cancel()
            self.app.invalidate()
        elif allow_force_cancel and not self._force_requested:
            self._force_requested = True
            self._task.cancel()

    def _image_line(self):
        badges = "  ".join(
            f"<badge-img>[Image #{i}]</badge-img> <muted>{max(1, len(data)//1024)} KB</muted>"
            for i, data in enumerate(self._images, 1)
        )
        return HTML("  " + badges)

    def _paste(self):
        try:
            value = read_clipboard()
            if isinstance(value, str):
                self._buffer.insert_text(value.replace("\r\n", "\n").replace("\r", "\n"))
            elif len(self._images) >= MAX_IMAGES:
                console.print(f"[yellow]每条消息最多附带 {MAX_IMAGES} 张图片。[/]")
            else:
                self._images.append(value)
                self.app.invalidate()
        except AppError as error:
            console.print(f"[yellow]{escape(error.message)}[/]")
        except Exception:
            console.print("[yellow]无法读取剪贴板，请重新复制图片或使用终端粘贴文字。[/]")

    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("escape", "v", eager=True)
        @kb.add("c-v", eager=True)
        def _(event):
            self._paste()

        @kb.add("backspace", filter=Condition(lambda: bool(self._images) and not self._buffer.cursor_position))
        def _(event):
            self._images.pop()
            self.app.invalidate()

        @kb.add("enter")
        def _(event):
            self._on_enter()

        @kb.add("c-c")
        def _(event):
            if self._task is not None:
                self._request_interrupt(allow_force_cancel=True)
            else:
                event.app.exit()

        @kb.add("escape")
        def _(event):
            if self._task is not None:
                self._request_interrupt(allow_force_cancel=False)
            else:
                self._buffer.reset()
                self._images.clear()

        @kb.add("c-d")
        def _(event):
            if self._task is None and not self._buffer.text and not self._images:
                event.app.exit()

        @kb.add("s-tab")
        def _(event):
            self.state.toggle_approval_mode()
            self.app.invalidate()

        return kb

    def _on_enter(self) -> None:
        if self._buffer.complete_state and self._buffer.complete_state.current_completion:
            self._buffer.apply_completion(self._buffer.complete_state.current_completion)
            return
        text = self._buffer.text.strip()
        images = getattr(self, "_images", [])
        if len(images) > MAX_IMAGES:
            console.print(f"[yellow]请在行首按 Backspace，将图片减至 {MAX_IMAGES} 张以内。[/]")
            return
        if images and text.startswith("/"):
            console.print("[yellow]命令不能附带图片，请先移除图片或改为普通消息。[/]")
            return
        if not text and not images:
            self._buffer.reset()
            return
        if self._task is not None:
            if text == "/revoke":
                self._request_interrupt()
                self._buffer.reset()
                return
            if text.startswith("/"):
                console.print("[dim]请先按 Esc 停止任务再运行命令，输入已保留。[/]")
                return
            try:
                if self._interrupt_requested:
                    if sum(len(batch) for _, batch in self._next_inputs) + len(images) > MAX_IMAGES:
                        console.print("[yellow]停止后待发送图片过多，输入已保留。[/]")
                        return
                    self._next_inputs.append((text, images))
                    label = "停止后作为新任务发送"
                elif (interrupt.accepts_steering(self.state.hctx.session_id)
                      and interrupt.steer(self.state.hctx, text, self._save_images(images))):
                    label = "已收到补充指令 · 等待当前操作收尾"
                else:
                    console.print("[dim]当前阶段无法插话，输入已保留。[/]")
                    return
            except (AppError, OSError) as error:
                console.print(f"[red]插话未保存，输入已保留。{escape(str(error))}[/]")
                return
            self._accept_input(text, images)
            console.print(f"[cyan]  ↳ {label}[/]")
            return
        if images:
            marker = latest_turn_marker(self.state.hctx.view.sync())
            if marker and marker.type not in (ev.TURN_END, ev.SESSION_END_SEED):
                console.print("[yellow]请先处理未结束的回合，图片和输入已保留。[/]")
                return
        self._terminal = _terminal_identity()
        if self._start_input(text, images):
            self._accept_input(text, images)

    def _accept_input(self, text, images):
        if text:
            self._buffer.history.append_string(text)
        self._buffer.reset()
        self._images = []
        print_user_echo(user_echo_text(text, images))

    def _save_images(self, images):
        store = AttachmentStore(self.state.hctx.workspace)
        return [store.save_clipboard(data) for data in images]

    def _start_input(self, text, images):
        try:
            coro = self._handle_input(text, self._save_images(images)) if images else self._handle_input(text)
        except (AppError, OSError) as error:
            console.print(f"[red]图片未发送，输入已保留。{escape(str(error))}[/]")
            return False
        self._task = self.app.create_background_task(self._run_foreground(coro))
        return True

    async def _run_foreground(self, coro) -> None:
        self._interrupt_requested = False
        try:
            await coro
        except asyncio.CancelledError:
            console.print("[bold yellow]⏸ 当前操作已取消[/]\n")
        except AppError as err:
            console.print(f"[bold red]✗ {escape(err.message)}[/]\n")
        except Exception as exc:
            console.print(f"[bold red]✗ {type(exc).__name__}: {escape(str(exc))}[/]\n")
        finally:
            self._task = None
            self._working = False
            self._interrupt_requested = False
            self._force_requested = False
            log = self.state.refresh_derived()
            self.app.invalidate()
            if self._next_inputs:
                text = "\n".join(t for t, _ in self._next_inputs)
                images = [img for _, batch in self._next_inputs for img in batch]
                self._next_inputs.clear()
                marker = latest_turn_marker(log)
                if not (marker and marker.type == ev.TURN_END and not self._buffer.text
                        and not self._images and self._start_input(text, images)):
                    self._images = images + self._images
                    self._buffer.insert_text(text)
                    console.print("[yellow]未自动发送，下一条消息已放回输入框。[/]")

    async def _handle_input(self, text: str, attachments=None) -> None:
        if text.startswith("/"):
            should_continue = await self._handle_command(text)
            if not should_continue:
                self.app.exit()
            return

        # Refuse normal chat nicely if a pending approval is waiting, and offer picker.
        log = self.state.hctx.view.sync()
        marker = latest_turn_marker(log)
        if marker is not None and marker.type == ev.TOOL_APPROVAL:
            console.print(
                f"[yellow]当前有未处理的待审批项 #{marker.seq}，请先处理后再发送新消息。[/]\n"
            )
            await self._resolve_pending_approval(marker)
            return

        row = manager.get_owned(self.state.session_id, self.state.user_id)
        if not row.title:
            manager.set_title(self.state.session_id, text[:80] or "图片对话")

        mode = self.state.consume_approval_mode_for_turn()
        self._set_working(True, "Working…")
        await self._drive_stream(run_turn(self.state.hctx, text, approval_mode=mode, attachments=attachments))

    async def _handle_command(self, text: str) -> bool:
        cmd_name, _, raw_args = text[1:].partition(" ")
        cmd_name = cmd_name.strip().lower()
        if cmd_name == "quit":
            cmd_name = "exit"
        command = COMMANDS.get(cmd_name)
        if command is None:
            console.print(f"[yellow]未知命令：/{escape(cmd_name)}，输入 /help 查看可用命令[/]\n")
            return True

        if cmd_name in ("resume", "approve"):
            result = command.handler(self.state, check_pending=self._check_session_state)
        elif command.takes_args:
            result = command.handler(self.state, raw_args.strip())
        else:
            result = command.handler(self.state)

        if asyncio.iscoroutine(result):
            result = await result
        return bool(result)

    async def _drive_stream(self, stream) -> None:
        pending_approval: ev.SessionEvent | None = None
        streamed_content: list[str] = []
        streamed_reasoning: list[str] = []

        async for event in stream:
            if event.type == ev.ASSISTANT_CHUNK:
                delta = str(event.data.get("delta") or "")
                thought = str(event.data.get("reasoning") or "")
                if thought:
                    streamed_reasoning.append(thought)
                    total = sum(len(x) for x in streamed_reasoning)
                    self._set_working(True, f"思考中… ({total} 字)")
                if delta:
                    streamed_content.append(delta)
                    total = sum(len(x) for x in streamed_content)
                    self._set_working(True, f"回复中… ({total} 字)")
                continue

            if event.type == ev.ASSISTANT_MESSAGE:
                streamed_content.clear()
                streamed_reasoning.clear()
                render_event(event)
                self._set_working(True, "Working…")
                continue

            if event.type == ev.TOOL_CALL:
                tool_name = str(event.data.get("name", ""))
                render_event(event)
                self._set_working(True, f"执行 {tool_name}…")
                continue

            if event.type == ev.TOOL_APPROVAL:
                pending_approval = event
                continue

            if event.type == ev.AGENT_INTERRUPT:
                if streamed_reasoning:
                    print_thinking("".join(streamed_reasoning))
                    streamed_reasoning.clear()
                if streamed_content:
                    print_assistant_markdown("".join(streamed_content))
                    streamed_content.clear()
                render_event(event)
                continue

            render_event(event)
            if event.type in (ev.TOOL_RESULT, ev.TURN_END):
                self.state.refresh_derived()
                self.app.invalidate()

        if pending_approval is not None:
            await self._resolve_pending_approval(pending_approval)

    async def _resolve_pending_approval(self, approval_event: ev.SessionEvent) -> None:
        self._set_working(False)
        choice = await prompt_approval(approval_event)
        if choice == "defer":
            console.print(
                f"[yellow]已保留待审批项 #{approval_event.seq}，稍后可输入 /approve 处理。[/]\n"
            )
            return
        approved = choice in ("approve", "approve_session")
        grant_rule = (
            approval_event.data.get("suggested_grant")
            if choice == "approve_session"
            else None
        )
        self._set_working(True, "继续执行…")
        terminal = None
        if approved and approval_event.data.get("source") == "mcp:desktop":
            if self._terminal and self._terminal == _terminal_identity():
                terminal = self._terminal
        await self._drive_stream(
            resume_turn(
                self.state.hctx,
                approval_event.seq,
                approved,
                terminal=terminal,
                grant_rule=grant_rule,
            )
        )

    async def _check_session_state(self) -> None:
        """Inspect current session state after startup or /resume."""
        log = self.state.refresh_derived()
        marker = latest_turn_marker(log)
        if marker is None:
            return
        if marker.type == ev.TOOL_APPROVAL:
            console.print(f"[yellow]检测到未处理的待审批项 #{marker.seq}：[/]\n")
            await self._resolve_pending_approval(marker)
        elif marker.type in (ev.TURN_START, ev.TOOL_APPROVAL_DECISION):
            console.print(
                f"[yellow]注意：该会话停留在未完成回合（执行序号 #{marker.seq}）。"
                "请核对实际状态后输入 /abort 结束旧回合。[/]\n"
            )

    async def _deliver_notifications(self, content: str, meta: dict) -> None:
        self._set_working(True, "汇总后台子代理结果…")
        try:
            await self._drive_stream(run_system_turn(self.state.hctx, content, meta=meta))
        except ConflictError:
            pass

    async def _tick(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.1)
                if self._working:
                    self._frame += 1
                    self.app.invalidate()
        except asyncio.CancelledError:
            pass

    async def _watch_notifications(self) -> None:
        """Deliver completed background subagent reports when the parent session is idle."""
        try:
            while True:
                await asyncio.sleep(0.8)
                if not self.is_idle:
                    continue
                log = self.state.hctx.view.sync()
                marker = latest_turn_marker(log)
                if marker is not None and marker.type not in (ev.TURN_END, ev.SESSION_END_SEED):
                    continue
                pending = pending_subagent_notifications(log)
                if not pending:
                    continue
                content, meta = format_subagent_notification(pending)
                self._task = self.app.create_background_task(
                    self._run_foreground(self._deliver_notifications(content, meta))
                )
        except asyncio.CancelledError:
            pass

    async def run(self, *, replay_initial: bool = False) -> None:
        print_welcome_banner(
            session_id=self.state.session_id,
            preset=self.state.preset,
            model=getattr(self.state.hctx.llm, "model", ""),
            approval_mode=self.state.approval_mode,
            mcp_summary=self.state.mcp_summary(),
            runtime_label=self.state.hctx.runtime_label(),
        )
        if replay_initial:
            log = self.state.hctx.store.read(self.state.session_id)
            replay_events(log)

        ticker = asyncio.ensure_future(self._tick())
        watcher = asyncio.ensure_future(self._watch_notifications())
        try:
            with patch_stdout(raw=True):
                self._task = self.app.create_background_task(
                    self._run_foreground(self._check_session_state())
                )
                await self.app.run_async()
        finally:
            ticker.cancel()
            watcher.cancel()
            killed = await self.state.jobs.shutdown()
            await asyncio.to_thread(self.state.hctx.close)
            if killed:
                console.print(f"[dim]退出时已终止 {killed} 个运行中的后台子代理[/]")

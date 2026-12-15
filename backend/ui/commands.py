"""Slash commands and shared session state for the Polyme Harness REPL."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from rich import box
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from core.errors import ValidationError
from harness import build_context, events as ev
from harness.context import HarnessContext
from harness.loop.jobs import STATUS_LABELS as JOB_STATUS_LABELS, JobRegistry
from harness.runtime import RuntimeProfile, host_mode
from harness.session import manager
from harness.tools.auto_review import auto_review_enabled
from harness.tools.registry import load_preset
from ui.picker import (
    prompt_fork_point,
    prompt_session_choice,
)
from ui.render import (
    ACCENT,
    BORDER,
    DANGER,
    INDIGO,
    MUTED,
    SUCCESS,
    WARN,
    console,
    extract_todos,
    latest_turn_marker,
    print_welcome_banner,
    replay_events,
)


@dataclass
class ReplState:
    """Mutable REPL view over the authoritative SQLite event log."""

    user_id: int
    session_id: str
    preset: str
    hctx: HarnessContext
    jobs: JobRegistry
    approval_mode: str = "manual"
    approval_mode_dirty: bool = False
    todos: list[dict[str, str]] = field(default_factory=list)

    def mcp_summary(self) -> str:
        statuses = self.hctx.tools.mcp_status()
        connected = [f"{s['name']}({len(s['tools'])})" for s in statuses if s.get("connected")]
        return " · ".join(connected)

    def refresh_derived(self) -> list[ev.SessionEvent]:
        """Re-derive UI indicators (todos, approval mode) from SQLite."""
        log = self.hctx.view.sync()
        self.todos = extract_todos(log)
        if not self.approval_mode_dirty:
            self.approval_mode = "auto" if auto_review_enabled(log) else "manual"
        return log

    def set_approval_mode(self, mode: str) -> None:
        if mode not in ("manual", "auto"):
            raise ValidationError("审批模式必须为 manual 或 auto")
        self.approval_mode = mode
        self.approval_mode_dirty = True

    def toggle_approval_mode(self) -> str:
        nxt = "auto" if self.approval_mode == "manual" else "manual"
        self.set_approval_mode(nxt)
        return nxt

    def consume_approval_mode_for_turn(self) -> str | None:
        if not self.approval_mode_dirty:
            return None
        self.approval_mode_dirty = False
        return self.approval_mode

    async def switch_session(
        self,
        row: Any,
        *,
        approval_mode: str | None = None,
    ) -> list[ev.SessionEvent]:
        jobs = JobRegistry(row.id)
        new_context = build_context(row.id, row.preset, jobs=jobs, local_allowed=host_mode() != "cloud")
        killed = await self.jobs.shutdown()
        if killed:
            console.print(f"[dim]已终止旧会话中的 {killed} 个后台子代理[/]\n")
        await asyncio.to_thread(self.hctx.close)
        self.jobs = jobs
        self.hctx = new_context
        self.session_id = row.id
        self.preset = row.preset
        if approval_mode is not None:
            self.approval_mode = approval_mode
            self.approval_mode_dirty = True
        else:
            self.approval_mode_dirty = False
        return self.refresh_derived()


@dataclass(frozen=True)
class SlashCommand:
    name: str
    description: str
    handler: Callable[..., Any]
    takes_args: bool = False


def cmd_help(state: ReplState) -> bool:
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_column("cmd", style=f"bold {ACCENT}", no_wrap=True)
    table.add_column("desc")
    for cmd in COMMANDS.values():
        table.add_row(f"/{cmd.name}", cmd.description)
    console.print(Panel(
        table,
        title=Text(" 可用斜杠命令 ", style=f"bold {ACCENT}"),
        title_align="left",
        box=box.ROUNDED,
        border_style=BORDER,
        padding=(0, 1),
        width=min(console.width - 2, 86),
    ))
    console.print(
        f"  [{MUTED}]快捷键：Shift+Tab 切换审批模式 · Ctrl+V 贴图 · Esc 中断/清空 · Ctrl+C 中断/退出 · Ctrl+D 退出[/]\n"
    )
    return True


def cmd_exit(state: ReplState) -> bool:
    console.print(f"[{MUTED}]再见 👋[/]\n")
    return False


def cmd_mode(state: ReplState, args: str = "") -> bool:
    mode = args.strip().lower()
    if not mode:
        color = SUCCESS if state.approval_mode == "auto" else WARN
        suffix = f" [{MUTED}]（将在下一轮生效）[/]" if state.approval_mode_dirty else ""
        console.print(f"当前审批模式：[bold {color}]● {state.approval_mode}[/]{suffix}")
        console.print(f"[{MUTED}]用法：/mode manual 或 /mode auto（也可按 Shift+Tab 切换）[/]\n")
        return True
    if mode not in ("manual", "auto"):
        console.print(f"[{DANGER}]无效模式，请使用 /mode manual 或 /mode auto[/]\n")
        return True
    state.set_approval_mode(mode)
    color = SUCCESS if mode == "auto" else WARN
    console.print(f"已切换审批模式为 [bold {color}]● {mode}[/] [{MUTED}]（下一轮对话生效并写入事件日志）[/]\n")
    return True


def cmd_status(state: ReplState) -> bool:
    log = state.refresh_derived()
    row = manager.get_owned(state.session_id, state.user_id)
    marker = latest_turn_marker(log)
    running_jobs = len(state.jobs.running())

    grid = Table.grid(padding=(0, 2))
    grid.add_column(style=MUTED, no_wrap=True, min_width=10)
    grid.add_column()
    grid.add_row("会话 ID", Text(state.session_id, style=ACCENT))
    grid.add_row("运行模式", Text(state.preset, style="bold"))
    rt_line, _, rt_path = state.hctx.runtime_label().partition("\n")
    grid.add_row("运行环境", Text(rt_line))
    if rt_path:
        grid.add_row("工作区", Text(rt_path, style=MUTED))
    grid.add_row("当前模型", Text(str(getattr(state.hctx.llm, "model", "")), style="bold"))
    mode_color = SUCCESS if state.approval_mode == "auto" else WARN
    grid.add_row("审批模式", Text(f"● {state.approval_mode}", style=f"bold {mode_color}"))
    grid.add_row("会话状态", Text(str(row.status)))
    ev_text = f"{state.hctx.view.last_seq + 1}" + (f"（最新状态标记 #{marker.seq} {marker.type}）" if marker else "")
    grid.add_row("事件总数", Text(ev_text))
    grid.add_row("后台子代理", Text(f"{running_jobs} 运行中 / {len(state.jobs.list())} 本进程已派发"))
    mcp_summary = state.mcp_summary()
    if mcp_summary:
        grid.add_row("MCP 服务", Text(mcp_summary, style=ACCENT))

    console.print(Panel(
        grid,
        title=Text(" 会话状态 ", style=f"bold {ACCENT}"),
        title_align="left",
        box=box.ROUNDED,
        border_style=BORDER,
        padding=(0, 1),
        width=min(console.width - 2, 86),
    ))
    console.print()
    return True


def cmd_revoke(state: ReplState) -> bool:
    state.hctx.tools.revoke_desktop()
    console.print(f"[{WARN}]桌面连接已关闭；再次操作需要重新授权。已发出的操作无法撤回。[/]\n")
    return True


def cmd_mcp(state: ReplState) -> bool:
    statuses = state.hctx.tools.mcp_status()
    if not statuses:
        console.print(f"[{MUTED}]（当前会话未挂载外部 MCP 服务；可在 var/mcp.json 或项目 .polyme/mcp.json 中配置 mcpServers）[/]\n")
        return True
    table = Table(show_header=True, box=box.SIMPLE, header_style=f"bold {MUTED}", padding=(0, 1))
    table.add_column("服务", style=f"bold {ACCENT}", no_wrap=True)
    table.add_column("传输", style=MUTED, no_wrap=True)
    table.add_column("状态", no_wrap=True)
    table.add_column("工具", style=MUTED)
    for item in statuses:
        if item["disabled"]:
            badge = f"[{MUTED}]disabled[/]"
        elif item.get("deferred"):
            badge = f"[{INDIGO}]○ 按需加载[/]"
        elif item["connected"]:
            badge = f"[{SUCCESS}]● connected ({len(item['tools'])})[/]"
        else:
            err = str(item.get("error") or "disconnected")
            badge = f"[{WARN if not item.get('error') else DANGER}]○ {escape(err)}[/]"
        tools_str = escape(", ".join(item["tools"])) if item["tools"] else "—"
        table.add_row(escape(item["name"]), escape(item["transport"]), badge, tools_str)
    console.print(Panel(
        table,
        title=Text(" MCP 服务与工具 ", style=f"bold {ACCENT}"),
        title_align="left",
        box=box.ROUNDED,
        border_style=BORDER,
        padding=(0, 1),
        width=min(console.width - 2, 92),
    ))
    console.print()
    return True


def cmd_usage(state: ReplState) -> bool:
    summary = manager.usage_summary(state.session_id)
    in_tok = summary.get("prompt_tokens", 0)
    out_tok = summary.get("completion_tokens", 0)
    total = summary.get("total_tokens", in_tok + out_tok)
    cached = summary.get("cached_tokens", 0)
    requests = summary.get("requests", 0)
    cost = summary.get("cost_usd")
    unpriced = summary.get("unpriced_models") or []

    grid = Table.grid(padding=(0, 2))
    grid.add_column(style=MUTED, no_wrap=True, min_width=10)
    grid.add_column()
    grid.add_row("请求次数", f"主循环 {summary.get('main_requests', requests)} 次 · 子代理 {summary.get('subagent_requests', 0)} 次")
    grid.add_row("模型审查", f"{summary.get('review_requests', 0)} 次（独立 {summary.get('dedicated_reviews', 0)} · 复用主模型 {summary.get('main_reviews', 0)}） · 本地 {summary.get('local_reviews', 0)} 次")
    grid.add_row("输入 tokens", f"{in_tok:,}" + (f"（缓存命中 {cached:,}）" if cached else ""))
    grid.add_row("输出 tokens", f"{out_tok:,}")
    grid.add_row("合计 tokens", Text(f"{total:,}", style="bold"))
    if cost is not None:
        grid.add_row("估算费用", Text(f"${float(cost):.6f}", style=f"bold {SUCCESS}"))
    elif unpriced:
        grid.add_row("估算费用", Text(f"—（未配置单价：{', '.join(unpriced)}）", style=MUTED))
    console.print(Panel(
        grid,
        title=Text(" Token 用量（含全部子代理） ", style=f"bold {ACCENT}"),
        subtitle=Text(" Token 与费用不含独立审查 ", style=MUTED),
        title_align="left",
        subtitle_align="right",
        box=box.ROUNDED,
        border_style=BORDER,
        padding=(0, 1),
        width=min(console.width - 2, 86),
    ))
    console.print()
    return True


def cmd_jobs(state: ReplState, args: str = "") -> bool:
    parts = args.strip().split()
    if len(parts) >= 2 and parts[0] == "kill":
        target = parts[1]
        job = state.jobs.kill(target)
        if job is None:
            console.print(f"[yellow]未找到运行中的后台任务 {escape(target)}[/]\n")
        else:
            console.print(
                f"[yellow]已向后台子代理 {escape(job.job_id)}（{escape(job.agent)}）发送中断信号[/]\n"
            )
        return True

    live_jobs = state.jobs.list()
    log = state.hctx.store.read(state.session_id)
    historical_bg = [
        e for e in log
        if e.type == ev.SUBAGENT_END and e.data.get("background") is True
    ]
    live_ids = {job.job_id for job in live_jobs}

    if not live_jobs and not historical_bg:
        console.print("[dim]（当前会话还没有后台子代理任务）[/]\n")
        return True

    if live_jobs:
        console.print("[bold]本进程后台子代理[/]")
        now = time.monotonic()
        for job in live_jobs:
            status_text = JOB_STATUS_LABELS.get(job.status, job.status)
            color = {"running": "cyan", "completed": "green", "failed": "red", "killed": "yellow"}.get(
                job.status, "dim"
            )
            elapsed = f" · {int(now - job.started_at)}s" if job.status == "running" else ""
            console.print(
                f"  [{color}]{escape(job.job_id)}[/]  [{color}][{escape(status_text)}][/]  "
                f"{escape(job.agent)} · 子会话 {job.child_session_id[:8]}{elapsed}"
            )
            console.print(f"      [dim]{escape(job.task[:100])}[/]")
        console.print("[dim]终止运行中任务：/jobs kill <job_id>[/]\n")

    older = [e for e in historical_bg if e.data.get("job_id") not in live_ids]
    if older:
        console.print("[bold]历史后台子代理记录[/]")
        for event in older[-10:]:
            data = event.data
            ref = str(data.get("job_id") or str(data.get("child_session_id", ""))[:8])
            status = JOB_STATUS_LABELS.get(str(data.get("status", "completed")), str(data.get("status", "")))
            console.print(
                f"  [dim]#{event.seq}  {escape(ref)}  [{escape(status)}]  "
                f"{escape(str(data.get('agent', '')))} · {escape(str(data.get('task', ''))[:80])}[/]"
            )
        console.print()
    return True


def cmd_events(state: ReplState, args: str = "") -> bool:
    limit = 20
    if args.strip():
        try:
            limit = max(1, min(200, int(args.strip())))
        except ValueError:
            console.print(f"[{DANGER}]用法：/events [条数]，例如 /events 30[/]\n")
            return True
    log = state.hctx.store.read(state.session_id)
    non_chunk = [e for e in log if e.type != ev.ASSISTANT_CHUNK]
    shown = non_chunk[-limit:]
    if not shown:
        console.print(f"[{MUTED}]（暂无事件）[/]\n")
        return True
    table = Table(show_header=True, box=box.SIMPLE, header_style=f"bold {MUTED}", padding=(0, 1))
    table.add_column("Seq", style=MUTED, justify="right", no_wrap=True)
    table.add_column("Event", style=ACCENT, no_wrap=True)
    table.add_column("Payload", style=MUTED)
    for event in shown:
        compact = json.dumps(event.data, ensure_ascii=False)
        if len(compact) > 110:
            compact = compact[:110] + "…"
        table.add_row(f"#{event.seq}", escape(event.type), escape(compact))
    console.print(Panel(
        table,
        title=Text(f" 最近 {len(shown)} 条关键事件（共 {len(log)} 条，已隐藏流式分片） ", style=f"bold {ACCENT}"),
        title_align="left",
        box=box.ROUNDED,
        border_style=BORDER,
        padding=(0, 1),
        width=min(console.width - 2, 100),
    ))
    console.print()
    return True


async def cmd_workspace(state: ReplState, args: str = "") -> bool:
    path = args.strip().strip('"')
    if not path:
        console.print(state.hctx.runtime_label(), markup=False)
        return True
    if state.hctx.runtime.mode != "local" and not state.hctx.runtime.legacy:
        raise ValidationError("Cloud 会话不允许切换本机目录")
    runtime = RuntimeProfile.local(None if path == "--managed" else path)
    return await cmd_new(state, runtime=runtime)


async def cmd_new(state: ReplState, args: str = "", *, runtime=None) -> bool:
    preset = args.strip() or state.preset
    load_preset(preset)
    runtime = runtime or state.hctx.runtime
    if runtime.legacy:
        runtime = RuntimeProfile.local()
    row = manager.create(state.user_id, preset, runtime=runtime)
    await state.switch_session(row, approval_mode=state.approval_mode if state.approval_mode == "auto" else None)
    print_welcome_banner(
        session_id=state.session_id,
        preset=state.preset,
        model=getattr(state.hctx.llm, "model", ""),
        approval_mode=state.approval_mode,
        mcp_summary=state.mcp_summary(),
        runtime_label=state.hctx.runtime_label(),
    )
    return True


async def cmd_resume(state: ReplState, *, check_pending: Callable[[], Any] | None = None) -> bool:
    _, sessions = manager.list_for_user(state.user_id, page_size=30)
    if not sessions:
        console.print("[dim]（还没有可恢复的历史会话）[/]\n")
        return True
    selected = await prompt_session_choice(sessions)
    if selected is None:
        return True
    row = manager.get_owned(selected, state.user_id)
    await state.switch_session(row)
    log = state.hctx.store.read(row.id)
    console.print(state.hctx.runtime_label(), markup=False)
    console.print(f"[bold cyan]已切换到会话 {row.id[:8]}[/] [dim]（{row.preset} · 共 {len(log)} 条事件）[/]\n")
    replay_events(log)
    if check_pending is not None:
        await check_pending()
    return True


async def cmd_fork(state: ReplState, args: str = "") -> bool:
    log = state.hctx.store.read(state.session_id)
    seq: int | None = None
    if args.strip():
        try:
            seq = int(args.strip())
        except ValueError:
            console.print("[red]用法：/fork [事件序号][/]\n")
            return True
    else:
        seq = await prompt_fork_point(log)
        if seq is None:
            console.print("[dim]（当前没有可分叉的已结束回合，或已取消）[/]\n")
            return True

    forked = manager.fork(state.session_id, state.user_id, seq)
    await state.switch_session(forked)
    note = "共享原项目文件" if state.hctx.workspace.project else "已复制工作区文件"
    console.print(
        f"[cyan]⑂ 已从 #{seq} 分叉出新会话 {forked.id[:8]}[/] [dim]（{note}）[/]\n"
    )
    return True


def cmd_abort(state: ReplState, args: str = "") -> bool:
    confirm_inactive = "--confirm-inactive" in args.split()
    log = state.hctx.store.read(state.session_id)
    marker = latest_turn_marker(log)
    if marker is None or marker.type not in (ev.TURN_START, ev.TOOL_APPROVAL_DECISION):
        console.print("[dim]当前会话没有卡在运行中的未完成回合。[/]\n")
        return True
    event = state.hctx.store.abort_turn(
        state.session_id, marker.seq, confirm_inactive=confirm_inactive
    )
    state.refresh_derived()
    console.print(
        f"[yellow][#{event.seq}] 已结束中断的回合（原标记 #{marker.seq}）。"
        "无结果的动作可能已经发生，请核对实际状态后再继续。[/]\n"
    )
    return True


async def cmd_approve(state: ReplState, *, check_pending: Callable[[], Any] | None = None) -> bool:
    log = state.hctx.store.read(state.session_id)
    marker = latest_turn_marker(log)
    if marker is None or marker.type != ev.TOOL_APPROVAL:
        console.print("[dim]当前没有待处理的审批项。[/]\n")
        return True
    if check_pending is not None:
        await check_pending()
    return True


COMMANDS: dict[str, SlashCommand] = {
    "help": SlashCommand("help", "查看所有可用命令和快捷键", cmd_help),
    "mode": SlashCommand("mode", "查看或切换审批模式：/mode [manual|auto]", cmd_mode, takes_args=True),
    "status": SlashCommand("status", "查看当前会话、模型、审批与 MCP 状态", cmd_status),
    "revoke": SlashCommand("revoke", "撤销当前桌面权限", cmd_revoke),
    "mcp": SlashCommand("mcp", "查看当前已挂载的 MCP 服务与可用工具", cmd_mcp),
    "usage": SlashCommand("usage", "查看当前会话（含子代理）Token 与费用汇总", cmd_usage),
    "jobs": SlashCommand("jobs", "查看或终止后台子代理：/jobs [kill <id>]", cmd_jobs, takes_args=True),
    "workspace": SlashCommand("workspace", "查看工作区或新建会话：/workspace [目录|--managed]", cmd_workspace, takes_args=True),
    "new": SlashCommand("new", "开启新会话：/new [preset]", cmd_new, takes_args=True),
    "resume": SlashCommand("resume", "选择并恢复历史会话，回放事件日志", cmd_resume),
    "fork": SlashCommand("fork", "从历史回合节点分叉新会话：/fork [seq]", cmd_fork, takes_args=True),
    "events": SlashCommand("events", "查看最近事件日志：/events [条数]", cmd_events, takes_args=True),
    "approve": SlashCommand("approve", "处理当前挂起的待审批项", cmd_approve),
    "abort": SlashCommand("abort", "结束异常退出后卡在 running 的旧回合", cmd_abort, takes_args=True),
    "exit": SlashCommand("exit", "退出交互式终端会话", cmd_exit),
}

"""Rich-based terminal rendering primitives for Polyme Harness events."""
from __future__ import annotations

import difflib
import json
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.markdown import Heading, Markdown
from rich.markup import escape
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from harness import events as ev
from harness.events import SessionEvent
from harness.loop.jobs import STATUS_LABELS as JOB_STATUS_LABELS

# Cohesive Slate & Sky palette (auto-downgrades gracefully on 256/16-color terminals)
ACCENT = "#38BDF8"      # sky-400
INDIGO = "#818CF8"      # indigo-400
SUCCESS = "#34D399"     # emerald-400
WARN = "#FBBF24"        # amber-400
DANGER = "#F87171"      # rose-400
MUTED = "#64748B"       # slate-500
BORDER = "#475569"      # slate-600
RAIL = "#334155"        # slate-700


class _LeftAlignedHeading(Heading):
    """Rich centers Markdown headings by default; left-align for wide terminals."""

    def __rich_console__(self, console, options):
        text = self.text
        text.justify = "left"
        yield text


Markdown.elements["heading_open"] = _LeftAlignedHeading

# Shared console: disable auto-highlight so only explicit semantic markup applies.
console = Console(highlight=False)

PREVIEW_MAX_LINES = 8
ARG_PREVIEW_LIMIT = 400


def _panel_width(max_width: int = 88) -> int:
    return max(44, min(console.width - 2, max_width))


def print_step(label: str, content: str = "", *, trailing_blank: bool = True) -> None:
    """Print one labeled block with clean 2-space hanging indent."""
    console.print(label)
    if content:
        console.print(Padding(content, (0, 0, 0, 2)))
    if trailing_blank:
        console.print()


def print_welcome_banner(
    *,
    session_id: str,
    preset: str,
    model: str,
    approval_mode: str,
    mcp_summary: str = "",
    runtime_label: str = "",
) -> None:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style=MUTED, no_wrap=True, min_width=6)
    grid.add_column()

    grid.add_row("模型", Text(model or "—", style="bold"))

    mode_row = Text()
    mode_row.append(preset, style="bold")
    mode_row.append("   ·   审批 ", style=MUTED)
    mode_color = SUCCESS if approval_mode == "auto" else WARN
    mode_row.append(f"● {approval_mode}", style=f"bold {mode_color}")
    grid.add_row("模式", mode_row)

    if runtime_label:
        line, _, path = runtime_label.partition("\n")
        grid.add_row("环境", Text(line))
        if path:
            grid.add_row("工作区", Text(path, style=MUTED))
    if mcp_summary:
        grid.add_row("MCP", Text(mcp_summary, style=ACCENT))

    title = Text.assemble(
        (" ◆ ", f"bold {ACCENT}"),
        ("Polyme Harness", "bold"),
        (" ", ""),
    )
    subtitle = Text(f" #{session_id[:8]} ", style=MUTED)

    console.print()
    console.print(Panel(
        grid,
        title=title,
        title_align="left",
        subtitle=subtitle,
        subtitle_align="right",
        box=box.ROUNDED,
        border_style=BORDER,
        padding=(0, 2),
        width=_panel_width(86),
    ))
    gap = "\n  " if console.width < 68 else "   "
    console.print(
        f"  [{ACCENT}]/help[/] [{MUTED}]命令[/]   "
        f"[{ACCENT}]/mcp[/] [{MUTED}]模块[/]   "
        f"[{ACCENT}]Shift+Tab[/] [{MUTED}]切换审批[/]{gap}"
        f"[{ACCENT}]Ctrl+V[/] [{MUTED}]贴图[/]   "
        f"[{ACCENT}]Esc[/] [{MUTED}]中断[/]"
    )
    console.print()


def user_echo_text(text, images):
    labels = " ".join(f"[Image #{i + 1}]" for i in range(len(images)))
    return f"{labels} {text}".strip()


def print_user_echo(text: str) -> None:
    console.print(Rule(style=RAIL))
    line = Text()
    line.append("❯ ", style=f"bold {ACCENT}")
    for idx, token in enumerate(text.split(" ")):
        if idx:
            line.append(" ")
        if token.startswith("[Image") and token.endswith("]"):
            line.append(token, style=f"bold {INDIGO}")
        else:
            line.append(token, style="bold")
    console.print(line)
    console.print()


def print_system_notification(text: str, *, max_lines: int = 12) -> None:
    console.print(f"[{INDIGO}]◇ system[/]")
    lines = text.splitlines() or [text]
    shown = lines[:max_lines]
    body_lines = [f"[{RAIL}]│[/] [{MUTED}]{escape(line)}[/]" for line in shown]
    if len(lines) > max_lines:
        body_lines.append(f"[{RAIL}]│[/] [{MUTED}]… +{len(lines) - max_lines} 行[/]")
    console.print(Padding("\n".join(body_lines), (0, 0, 0, 2)))
    console.print()


def print_assistant_markdown(content: str) -> None:
    console.print(f"[bold {SUCCESS}]✦ Assistant[/]")
    console.print(Padding(Markdown(content, code_theme="monokai"), (0, 0, 0, 2)))
    console.print()


def print_thinking(reasoning: str) -> None:
    text = reasoning.strip()
    if not text:
        return
    lines = text.splitlines()
    max_lines = 10
    shown = lines[:max_lines]
    console.print(f"[{MUTED}]✻ Thinking[/]")
    body = [f"[{RAIL}]│[/] [italic {MUTED}]{escape(line)}[/]" for line in shown]
    if len(lines) > max_lines:
        body.append(f"[{RAIL}]│[/] [{MUTED}]… +{len(lines) - max_lines} 行[/]")
    console.print(Padding("\n".join(body), (0, 0, 0, 2)))
    console.print()


def _safe_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _truncate(text: Any, limit: int = 160) -> str:
    clean = str(text).strip()
    if len(clean) > limit:
        clean = clean[:limit] + "…"
    return escape(clean)


def _preview_numbered(content: str, max_lines: int = PREVIEW_MAX_LINES) -> str:
    lines = content.splitlines()
    if not lines:
        return ""
    width = len(str(len(lines)))
    out = [
        f"[{RAIL}]│[/] [{MUTED}]{i:>{width}}[/] {escape(line)}"
        for i, line in enumerate(lines[:max_lines], 1)
    ]
    if len(lines) > max_lines:
        out.append(f"[{RAIL}]│[/] [{MUTED}]… +{len(lines) - max_lines} 行[/]")
    return "\n".join(out)


def _preview_diff(old: str, new: str, max_lines: int = 24) -> str:
    out: list[str] = []
    for line in difflib.ndiff(old.splitlines(), new.splitlines()):
        tag, body = line[:2], escape(line[2:])
        if tag == "- ":
            out.append(f"[{RAIL}]│[/] [{DANGER}]- {body}[/]")
        elif tag == "+ ":
            out.append(f"[{RAIL}]│[/] [{SUCCESS}]+ {body}[/]")
        elif tag == "  ":
            out.append(f"[{RAIL}]│[/] [{MUTED}]  {body}[/]")
    if len(out) > max_lines:
        remaining = len(out) - max_lines
        out = out[:max_lines] + [f"[{RAIL}]│[/] [{MUTED}]… +{remaining} 行[/]"]
    return "\n".join(out)


def _format_args_inline(args: dict[str, Any], raw: str) -> str:
    if not args:
        return _truncate(raw, ARG_PREVIEW_LIMIT)
    parts: list[str] = []
    for key, value in args.items():
        if key in ("content", "old_string", "new_string") and isinstance(value, str) and len(value) > 60:
            shown = value[:60].replace("\n", "\\n") + "…"
        else:
            shown = json.dumps(value, ensure_ascii=False)
            if len(shown) > 120:
                shown = shown[:120] + "…"
        parts.append(f"{key}={shown}")
    return _truncate(", ".join(parts), ARG_PREVIEW_LIMIT)


def print_tool_call(name: str, raw_args: str) -> None:
    args = _safe_json(raw_args)
    if name in ("edit", "write") and isinstance(args.get("path"), str):
        path = escape(args["path"])
        console.print(f"[{ACCENT}]●[/] [bold]{escape(name)}[/]([{ACCENT}]{path}[/])")
        preview = (
            _preview_diff(str(args.get("old_string", "")), str(args.get("new_string", "")))
            if name == "edit"
            else _preview_numbered(str(args.get("content", "")))
        )
        if preview:
            console.print(Padding(preview, (0, 0, 0, 2)))
        return
    inline = _format_args_inline(args, raw_args)
    console.print(f"[{ACCENT}]●[/] [bold]{escape(name)}[/]([{MUTED}]{inline}[/])")


def print_approval_preview(event: SessionEvent) -> None:
    """Render a high-visibility approval card right above the interactive picker."""
    data = event.data
    name = str(data.get("name", ""))
    raw_args = str(data.get("arguments", "") or "{}")
    reason = str(data.get("reason", "")).strip()
    args = _safe_json(raw_args)

    grid = Table.grid(padding=(0, 2))
    grid.add_column(style=MUTED, no_wrap=True, min_width=6)
    grid.add_column()

    grid.add_row("工具", Text(name, style="bold"))
    if reason:
        grid.add_row("说明", Text(reason))
    if data.get("desktop_target"):
        target = data["desktop_target"]
        grid.add_row("目标", Text(f"{target['program']} · {target['title']} · {target['hwnd']}", style=ACCENT))
        if target.get("control"):
            grid.add_row("控件", Text(str(target["control"]), style="bold"))
        elif "x" in args:
            grid.add_row("坐标", Text(f"截图 {target.get('image_size')} · 坐标未绑定语义控件", style=WARN))
    if data.get("local_root"):
        grid.add_row("工作区", Text(str(data["local_root"]), style=ACCENT))

    sections: list[Any] = [grid]
    if data.get("local_root") and name == "bash":
        cmd = str(args.get("command", ""))
        sections.append(Text())
        sections.append(Panel(
            Text(cmd, style="bold"),
            title=Text(" 本机 Shell · 完整命令 ", style=f"bold {WARN}"),
            title_align="left",
            box=box.ROUNDED,
            border_style=BORDER,
            padding=(0, 1),
        ))
    elif name == "edit" and isinstance(args.get("path"), str):
        grid.add_row("文件", Text(str(args["path"]), style=ACCENT))
        diff = _preview_diff(str(args.get("old_string", "")), str(args.get("new_string", "")))
        if diff:
            sections.append(Text())
            sections.append(Text.from_markup(diff))
    elif name == "write" and isinstance(args.get("path"), str):
        grid.add_row("文件", Text(str(args["path"]), style=ACCENT))
        preview = _preview_numbered(str(args.get("content", "")))
        if preview:
            sections.append(Text())
            sections.append(Text.from_markup(preview))
    else:
        grid.add_row("参数", Text(_format_args_inline(args, raw_args), style=MUTED))

    console.print(Panel(
        Group(*sections),
        title=Text(f" ⚠ 待审批 #{event.seq} ", style=f"bold {WARN}"),
        title_align="left",
        box=box.ROUNDED,
        border_style=WARN,
        padding=(0, 2),
        width=_panel_width(88),
    ))
    console.print()


def print_auto_review(event: SessionEvent) -> None:
    data = event.data
    verdict = str(data.get("verdict", "ask"))
    status = str(data.get("review_status", "completed"))
    reason = str(data.get("reason", "")).strip()
    facts = data.get("action_facts") or {}

    color = {"allow": SUCCESS, "block": DANGER, "ask": WARN}.get(verdict, WARN)
    status_suffix = f" [{MUTED}]({escape(status)})[/]" if status and status != "completed" else ""
    route_suffix = (
        f" [{MUTED}]· {escape(str(data.get('review_model', '')))}[/]"
        if data.get("review_route") == "dedicated"
        else ""
    )
    header = f"  [{RAIL}]├[/] [{color}]◈ auto_review · {escape(verdict)}[/]{status_suffix}{route_suffix}"
    fact_bits = [
        f"{k}={v}" for k, v in facts.items()
        if k in ("tool", "source", "path", "operation", "program")
    ]
    detail_parts = []
    if fact_bits:
        detail_parts.append(f"[{MUTED}]{escape(' · '.join(fact_bits))}[/]")
    if reason:
        detail_parts.append(f"[{MUTED}]{escape(reason)}[/]")
    console.print(header)
    if detail_parts:
        console.print(f"  [{RAIL}]│[/]   " + "  ".join(detail_parts))


def print_tool_result(event: SessionEvent) -> None:
    data = event.data
    name = str(data.get("name", ""))
    content = str(data.get("content", ""))
    is_error = bool(data.get("is_error"))
    attachments = data.get("attachments") or []

    if is_error:
        console.print(f"  [{RAIL}]⎿[/]  [bold {DANGER}]✗[/] [{DANGER}]{escape(name)} → {_truncate(content, 240)}[/]")
        console.print()
        return

    if name.startswith("desktop_"):
        summary = _safe_json(content.splitlines()[0] if content else "")
        if summary:
            keys = ("status", "interaction", "channel", "delivery", "count", "control_count", "completed", "warnings", "error")
            facts = " · ".join(f"{key}={summary[key]}" for key in keys if key in summary)
            window = summary.get("window")
            title = window.get("title", "") if isinstance(window, dict) else ""
            img_badge = f" [{INDIGO}](+{len(attachments)} img)[/]" if attachments else ""
            console.print(
                f"  [{RAIL}]⎿[/]  [{SUCCESS}]✓[/] [{MUTED}]{escape(name)}[/] "
                f"{escape(title)} [{MUTED}]{escape(facts)}[/]{img_badge}"
            )
            console.print()
            return

    img_badge = f" [{INDIGO}](+{len(attachments)} image)[/]" if attachments else ""
    lines = content.splitlines()
    if name == "read":
        console.print(f"  [{RAIL}]⎿[/]  [{SUCCESS}]✓[/] [{MUTED}]read · {len(lines)} 行[/]{img_badge}")
        for line in lines[:PREVIEW_MAX_LINES]:
            console.print(f"     [{RAIL}]│[/] [{MUTED}]{escape(line)}[/]")
        if len(lines) > PREVIEW_MAX_LINES:
            console.print(f"     [{RAIL}]│[/] [{MUTED}]… +{len(lines) - PREVIEW_MAX_LINES} 行[/]")
        console.print()
        return

    if len(lines) > 4:
        console.print(f"  [{RAIL}]⎿[/]  [{SUCCESS}]✓[/] [{MUTED}]{escape(name)}[/]{img_badge}")
        for line in lines[:4]:
            console.print(f"     [{RAIL}]│[/] [{MUTED}]{escape(line)}[/]")
        console.print(f"     [{RAIL}]│[/] [{MUTED}]… +{len(lines) - 4} 行[/]")
        console.print()
    else:
        console.print(f"  [{RAIL}]⎿[/]  [{SUCCESS}]✓[/] [{MUTED}]{escape(name)} → {_truncate(content, 260)}[/]{img_badge}")
        console.print()


def render_event(event: SessionEvent, *, replay: bool = False) -> None:
    """Render one persisted SessionEvent to the shared Rich console."""
    etype = event.type
    data = event.data

    if etype == ev.USER_MESSAGE:
        if replay:
            print_user_echo(user_echo_text(str(data.get("content", "")), data.get("attachments", [])))
        return

    if etype == ev.SYSTEM_NOTIFICATION:
        print_system_notification(str(data.get("content", "")))
        return

    if etype == ev.ASSISTANT_MESSAGE:
        reasoning = str(data.get("reasoning") or "").strip()
        content = str(data.get("content") or "").strip()
        if reasoning:
            print_thinking(reasoning)
        if content:
            print_assistant_markdown(content)
        return

    if etype == ev.TOOL_CALL:
        print_tool_call(str(data.get("name", "")), str(data.get("arguments", "") or "{}"))
        return

    if etype == ev.TOOL_AUTO_REVIEW:
        print_auto_review(event)
        return

    if etype == ev.TOOL_APPROVAL:
        if replay:
            print_approval_preview(event)
        return

    if etype == ev.TOOL_APPROVAL_DECISION:
        approved = bool(data.get("approved"))
        seq = data.get("approval_seq")
        name = escape(str(data.get("name", "")))
        rule = data.get("grant_rule")
        rule_tag = f" [{ACCENT}]· 已记住同类[/]" if approved and isinstance(rule, dict) else ""
        if approved:
            console.print(f"  [{RAIL}]├[/] [{SUCCESS}]✔ 已批准 #{seq}[/] [{MUTED}]· {name}[/]{rule_tag}")
        else:
            console.print(f"  [{RAIL}]├[/] [{DANGER}]✘ 已拒绝 #{seq}[/] [{MUTED}]· {name}[/]")
        return

    if etype == ev.TOOL_RESULT:
        print_tool_result(event)
        return

    if etype == ev.SUBAGENT_START:
        agent = escape(str(data.get("agent", "")))
        mode = "后台" if data.get("background") else "同步"
        ref = escape(str(data.get("job_id") or str(data.get("child_session_id", ""))[:8]))
        task = _truncate(data.get("task", ""), 100)
        print_step(f"[{INDIGO}]⑂ subagent · {agent}[/] [{MUTED}]({mode} · {ref})[/]", f"[{MUTED}]{task}[/]")
        return

    if etype == ev.SUBAGENT_END:
        agent = escape(str(data.get("agent", "")))
        ref = escape(str(data.get("job_id") or str(data.get("child_session_id", ""))[:8]))
        status = JOB_STATUS_LABELS.get(str(data.get("status", "completed")), str(data.get("status", "完成")))
        steps = data.get("steps", 0)
        tokens = (data.get("usage") or {}).get("total_tokens", 0)
        print_step(
            f"[{INDIGO}]⑂ subagent 结束 · {agent}[/] [{MUTED}]({ref})[/]",
            f"[{MUTED}]{escape(status)} · {steps} 步 · {tokens} tokens[/]",
        )
        return

    if etype == ev.COMPACTION_SUMMARY:
        covered = data.get("covers_to_seq", "?")
        console.print(f"[{MUTED}]◇ compaction · 已压缩早期上下文至 #{covered}[/]\n")
        return

    if etype == ev.AGENT_ERROR:
        print_step(f"[bold {DANGER}]✗ agent/error[/]", f"[{DANGER}]{escape(str(data.get('message', '')))}[/]")
        return

    if etype == ev.AGENT_INTERRUPT:
        if data.get("steering"):
            console.print(f"[{ACCENT}]  ↳ 正在按补充指令重新规划…[/]\n")
            return
        where = escape(str(data.get("where", "")))
        print_step(f"[bold {WARN}]⏸ 已中断[/]", f"[{MUTED}]位置：{where}[/]" if where else "")
        return


def replay_events(log: list[SessionEvent]) -> None:
    """Replay a session's event log using the exact same Rich formatting."""
    for event in log:
        render_event(event, replay=True)


def extract_todos(log: list[SessionEvent]) -> list[dict[str, str]]:
    """Derive the latest todo list from persisted `todo_write` tool calls."""
    seed_seq = -1
    for event in reversed(log):
        if event.type == ev.SESSION_END_SEED:
            seed_seq = event.seq
            break

    for event in reversed(log):
        if event.seq <= seed_seq:
            break
        if event.type == ev.TOOL_CALL and event.data.get("name") == "todo_write":
            args = _safe_json(event.data.get("arguments", "{}"))
            todos = args.get("todos")
            if isinstance(todos, list):
                valid = [
                    {
                        "content": str(item.get("content", "")),
                        "status": str(item.get("status", "pending")),
                    }
                    for item in todos
                    if isinstance(item, dict) and item.get("content")
                ]
                if valid:
                    return valid
    return []


def latest_turn_marker(log: list[SessionEvent]) -> SessionEvent | None:
    """Return the newest event in `TURN_STATE_TYPES`, or None."""
    for event in reversed(log):
        if event.type in ev.TURN_STATE_TYPES:
            return event
    return None

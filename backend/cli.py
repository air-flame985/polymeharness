"""Run Polyme Harness from the terminal."""
import argparse
import asyncio
import json
from pathlib import Path
import sys

from core.database import Base, engine
from core.errors import AppError, ValidationError
from harness import build_context, events as ev, resume_turn, run_turn
from harness.llm.registry import build_adapter
from harness.runtime import RuntimeProfile, host_mode
from harness.session import manager
from harness.session.sqlite_store import SqliteSessionStore
from harness.tools.registry import ToolRegistry, load_preset

LOCAL_USER = 1


async def display(events, session_id: str) -> None:
    async for event in events:
        data = event.data
        if event.type in (ev.TOOL_CALL, ev.TOOL_RESULT, ev.TOOL_APPROVAL_DECISION, ev.TOOL_AUTO_REVIEW):
            print(f"[{event.seq}] {event.type} {json.dumps(data, ensure_ascii=False)}", flush=True)
        elif event.type == ev.TOOL_APPROVAL:
            print(f"[{event.seq}] {event.type} {json.dumps(data, ensure_ascii=False)}")
            print(f"继续：approve {session_id} {event.seq} 或 deny {session_id} {event.seq}", flush=True)
        elif event.type == ev.ASSISTANT_MESSAGE and data.get("content"):
            print(data["content"], flush=True)
        elif event.type == ev.AGENT_ERROR:
            print(f"[{event.seq}] {event.type} {data['message']}", flush=True)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    chat = commands.add_parser("chat", help="发送消息，或开启新会话")
    chat.add_argument("text")
    chat.add_argument("--session")
    chat.add_argument("--preset")
    chat.add_argument("--approval-mode", choices=("manual", "auto"),
                      help="设置当前会话的审批模式，省略时沿用上次设置，默认 manual")
    repl = commands.add_parser("repl", help="启动常驻交互式终端会话")
    repl.add_argument("--session")
    repl.add_argument("--preset")
    repl.add_argument("--approval-mode", choices=("manual", "auto"),
                      help="设置当前会话的审批模式，省略时沿用上次设置，默认 manual")
    mcp = commands.add_parser("mcp", help="查看当前环境已发现的 MCP 服务与工具")
    for entry in (chat, repl, mcp):
        group = entry.add_mutually_exclusive_group()
        group.add_argument("-w", "--workspace", help="打开本地项目目录")
        group.add_argument("--managed", action="store_true", help="使用会话独立目录")
    for name, help_text in (("approve", "批准当前工具调用"), ("deny", "拒绝当前工具调用")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("session")
        command.add_argument("approval_seq", type=int)
    events = commands.add_parser("events", help="读取会话事件 JSONL")
    events.add_argument("session")
    abort = commands.add_parser("abort-turn", help="结束原进程已退出的未完成回合")
    abort.add_argument("session")
    abort.add_argument("running_seq", type=int,
                       help="最后的运行标记序号，即 turn/start 或 tool/approval_decision")
    abort.add_argument("--confirm-inactive", action="store_true",
                       help="仅用于旧记录，表示你已确认原进程退出并核对工具结果")
    commands.add_parser("sessions", help="列出最近的会话")
    return parser.parse_args()


async def main() -> int:
    from contextlib import ExitStack
    with ExitStack() as cleanup:
        return await _main(parse_args(), cleanup)


def new_runtime(args):
    if host_mode() == "cloud":
        if getattr(args, "workspace", None):
            raise ValidationError("Cloud 仅允许托管工作区")
        return RuntimeProfile()
    if getattr(args, "workspace", None):
        return RuntimeProfile.local(args.workspace)
    if getattr(args, "managed", False):
        return RuntimeProfile.local()
    if args.command in ("repl", "mcp") or host_mode() == "local":
        if host_mode() == "auto" and args.command == "repl":
            print(f"本机项目 · {Path.cwd()}\n允许文件工具读取项目，Shell 以当前用户运行。")
            if input("信任并打开此目录？[y/N，默认使用独立目录] ").strip().lower() not in {"y", "yes"}:
                return RuntimeProfile.local()
        return RuntimeProfile.local(Path.cwd())
    return RuntimeProfile()


async def _main(args, cleanup) -> int:
    local_allowed = host_mode() != "cloud"
    if args.command in ("chat", "repl") and args.session and (args.workspace or args.managed):
        raise ValidationError("恢复会话时沿用原工作区，请勿同时指定 -w 或 --managed")
    Base.metadata.create_all(engine)

    if args.command == "mcp":
        runtime = new_runtime(args)
        reg = ToolRegistry("standard", runtime=runtime, workspace_root=runtime.project)
        cleanup.callback(reg.close)
        statuses = reg.mcp_status()
        if not statuses:
            print("当前未配置任何外部 MCP 服务。")
            return 0
        for item in statuses:
            state = "disabled" if item["disabled"] else ("connected" if item["connected"] else f"error: {item['error']}")
            if item.get("deferred"):
                state = "on demand"
            print(f"{item['name']} ({item['transport']}) [{state}]")
            for tool_name in item["tools"]:
                print(f"  - {tool_name}")
        return 0

    if args.command == "sessions":
        _, sessions = manager.list_for_user(LOCAL_USER)
        for row in sessions:
            print(f"{row.id}  {row.status}  {row.preset}  {row.title}")
        return 0
    if args.command == "events":
        manager.get_owned(args.session, LOCAL_USER)
        for event in SqliteSessionStore().read(args.session):
            print(json.dumps(event.to_dict(), ensure_ascii=False))
        return 0
    if args.command == "abort-turn":
        row = manager.get_owned(args.session, LOCAL_USER)
        if row.parent_id:
            raise ValidationError("子代理会话仅供查看事件")
        event = SqliteSessionStore().abort_turn(
            row.id, args.running_seq, confirm_inactive=args.confirm_inactive,
        )
        print(f"[{event.seq}] 已结束中断的回合。无结果的动作可能已经发生，请核对实际状态后再继续。")
        return 0
    if args.command == "chat":
        text = args.text.strip()
        if not text:
            raise ValidationError("消息不能为空")
        if args.session:
            row = manager.get_owned(args.session, LOCAL_USER)
            if row.parent_id:
                raise ValidationError("子代理会话仅供查看事件")
            if args.preset and args.preset != row.preset:
                raise ValidationError("不能更改已有会话的运行模式")
        else:
            from core.config import get_settings
            preset = args.preset or get_settings().harness_preset
            load_preset(preset)
            build_adapter()  # Validate provider configuration before creating a session.
            row = manager.create(LOCAL_USER, preset, title=text[:80], runtime=new_runtime(args))
        hctx = build_context(row.id, row.preset, local_allowed=local_allowed)
        cleanup.callback(hctx.close)
        print(f"session {row.id}", flush=True)
        await display(run_turn(hctx, text, approval_mode=args.approval_mode), row.id)
        return 0
    if args.command == "repl":
        if not sys.stdin.isatty():
            raise ValidationError("repl 需要在交互式终端中运行")
        resuming = bool(args.session)
        if args.session:
            row = manager.get_owned(args.session, LOCAL_USER)
            if row.parent_id:
                raise ValidationError("子代理会话仅供查看事件")
            if args.preset and args.preset != row.preset:
                raise ValidationError("不能更改已有会话的运行模式")
        else:
            from core.config import get_settings
            preset = args.preset or get_settings().harness_preset
            load_preset(preset)
            build_adapter()
            row = manager.create(LOCAL_USER, preset, runtime=new_runtime(args))
        from harness.loop.jobs import JobRegistry
        from ui.commands import ReplState
        from ui.repl import HarnessRepl

        jobs = JobRegistry(row.id)
        hctx = build_context(row.id, row.preset, jobs=jobs, local_allowed=local_allowed)
        cleanup.callback(hctx.close)
        state = ReplState(
            user_id=LOCAL_USER,
            session_id=row.id,
            preset=row.preset,
            hctx=hctx,
            jobs=jobs,
        )
        state.refresh_derived()
        if args.approval_mode is not None:
            state.set_approval_mode(args.approval_mode)
        repl = HarnessRepl(state)
        cleanup.pop_all()  # REPL owns session contexts across /new and /resume.
        await repl.run(replay_initial=resuming)
        return 0
    row = manager.get_owned(args.session, LOCAL_USER)
    if row.parent_id:
        raise ValidationError("子代理会话仅供查看事件")
    hctx = build_context(row.id, row.preset, local_allowed=local_allowed)
    cleanup.callback(hctx.close)
    await display(resume_turn(hctx, args.approval_seq, args.command == "approve"), row.id)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except AppError as error:
        raise SystemExit(error.message) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None

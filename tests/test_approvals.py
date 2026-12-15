"""Offline regressions for approval state and tool execution."""
import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

# Imports bind the default store to this directory, never to the user's DB.
_runtime = tempfile.TemporaryDirectory(prefix="polyme-approval-test-")
_old_var_dir = os.environ.get("VAR_DIR")
os.environ["VAR_DIR"] = _runtime.name

from core.database import Base, engine
from core.errors import ConflictError
from harness import events as ev, resume_turn, run_turn
from harness.context import HarnessContext
from harness.llm.base import LLMDelta, LLMResult, LLMToolCall
from harness.llm.openai_compatible import OpenAICompatibleAdapter
from harness.loop.hooks import PRE_EXECUTE, HookBus
from harness.sandbox.local import LocalSandbox
from harness.sandbox.workspace import Workspace
from harness.session import manager
from harness.session.projection import derive_messages
from harness.session.sqlite_store import SqliteSessionStore
from harness.tools.approval import ALLOW, ASK, DENY, Decision
from harness.tools.registry import ToolRegistry


def tearDownModule():
    engine.dispose()
    _runtime.cleanup()
    if _old_var_dir is None:
        os.environ.pop("VAR_DIR", None)
    else:
        os.environ["VAR_DIR"] = _old_var_dir


def call(call_id):
    return LLMToolCall(call_id, "write", '{"path":"notes.txt","content":"approved"}')


class ScriptedModel:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.requests = 0

    async def stream(self, messages, tools=None):
        self.requests += 1
        yield LLMDelta(result=next(self.replies))


async def collect(events):
    return [event async for event in events]


class Approvals(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def context(self, *replies, verdict=ASK, stops_turn=False, max_steps=6):
        session = manager.create(1, "standard")
        workspace = Workspace(session.id)
        registry = ToolRegistry(definition={"tools": ["write"]})
        store = SqliteSessionStore()
        self.executions = 0
        self.verdict = verdict

        async def count(_, path, content):
            if self.verdict == ASK:
                log = store.read(session.id)
                self.assertEqual(log[-1].type, ev.TOOL_APPROVAL_DECISION)
            self.executions += 1
            return f"execution {self.executions}"

        registry._specs["write"] = replace(registry.get("write"), handler=count, stops_turn=stops_turn)
        hooks = HookBus()
        hooks.on(PRE_EXECUTE, "test-policy", lambda *_: Decision(self.verdict, "requires approval"))
        return HarnessContext(
            session.id, store, ScriptedModel(*replies), registry, workspace,
            LocalSandbox(workspace), hooks, "test", max_steps, 48_000,
        )

    async def pause(self, hctx):
        log = await collect(run_turn(hctx, "write a note"))
        self.assertEqual(log[-1].type, ev.TOOL_APPROVAL)
        self.assertEqual(log[-2].type, ev.STEP_END)
        self.assertEqual(manager.get_owned(hctx.session_id, 1).status, "awaiting_approval")
        return log[-1]

    async def stalled(self):
        ctx = self.context()
        started, closed = asyncio.Event(), asyncio.Event()
        messages_seen = []

        async def stream(messages, tools):
            messages_seen.append(messages)
            if len(messages_seen) == 1:
                yield LLMDelta(content="partial")
                try:
                    started.set()
                    await asyncio.Event().wait()
                finally:
                    closed.set()
            yield LLMDelta(result=LLMResult(content="done"))

        ctx.llm.stream = stream
        task = asyncio.create_task(collect(run_turn(ctx, "original")))
        await asyncio.wait_for(started.wait(), 3)
        return ctx, closed, task, messages_seen

    async def test_repl_steering_cancels_stalled_stream_and_combines_intent(self):
        from ui.repl import HarnessRepl
        from unittest.mock import Mock
        from harness.tools.auto_review import current_user_message
        ctx, closed, task, seen = await self.stalled()
        ui = object.__new__(HarnessRepl)
        ui.state = Mock(hctx=ctx)
        ui._task = task
        ui._interrupt_requested = False
        ui._buffer = Mock(complete_state=None)
        with redirect_stdout(io.StringIO()):
            for text in ("first", "second"):
                ui._buffer.text = text
                ui._on_enter()
        await asyncio.wait_for(task, 3)
        self.assertTrue(closed.is_set())
        self.assertEqual([e["content"] for e in seen[-1] if e["role"] == "user"],
                         ["original", "first", "second"])
        log = ctx.store.read(ctx.session_id)
        self.assertEqual(sum(e.type == ev.TURN_START for e in log), 1)
        self.assertEqual(sum(e.type == ev.USER_STEER for e in log), 2)
        self.assertEqual(sum(e.type == ev.ASSISTANT_CHUNK for e in log), 1)
        self.assertIn("second", current_user_message(log).data["content"])
        self.assertEqual(log[-1].data["outcome"], "complete")

    async def test_stop_and_forced_cancel_leave_session_idle(self):
        from harness.loop import interrupt
        for force in (False, True):
            ctx, closed, task, _ = await self.stalled()
            if force:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            else:
                self.assertTrue(interrupt.request(ctx.session_id))
                await asyncio.wait_for(task, 3)
            self.assertTrue(closed.is_set())
            log = ctx.store.read(ctx.session_id)
            self.assertEqual(log[-1].type, ev.TURN_END)
            self.assertEqual(log[-1].data["outcome"], "interrupted")
            self.assertEqual(manager.get_owned(ctx.session_id, 1).status, "idle")
            self.assertFalse(interrupt.request(ctx.session_id))
            await collect(run_turn(ctx, "replacement"))
            self.assertEqual(manager.get_owned(ctx.session_id, 1).status, "idle")

    async def test_steering_skips_unstarted_actions(self):
        from harness.loop import interrupt
        ctx = self.context(LLMResult(tool_calls=[call("a"), call("b")]), LLMResult(content="new"), verdict=ALLOW)
        async for event in run_turn(ctx, "write"):
            if event.type == ev.TOOL_RESULT and event.data["tool_call_id"] == "a":
                self.assertTrue(interrupt.steer(ctx, "stop writing"))
        self.assertEqual(self.executions, 1)
        log = ctx.store.read(ctx.session_id)
        messages = derive_messages(log, "test")
        self.assertEqual([m["role"] for m in messages[-4:]], ["tool", "tool", "user", "assistant"])
        self.assertIn("尚未执行", messages[-3]["content"])

    async def test_interrupt_shell_cleans_up_process_group(self):
        from harness.sandbox import local
        from unittest.mock import Mock
        ctx = self.context()
        ctx.workspace.ensure()
        proc = Mock()
        proc.wait = AsyncMock()
        started = asyncio.Event()

        async def communicate():
            if not started.is_set():
                started.set()
                await asyncio.Event().wait()
            return b"", b""

        proc.communicate = communicate
        with patch.object(local, "os", Mock(name="os")) as fake_os,                 patch.object(local, "_child_env", return_value={}),                 patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc)),                 patch.object(local, "_kill_tree") as kill:
            fake_os.name = "posix"
            task = asyncio.create_task(ctx.sandbox.run("example"))
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            kill.assert_called_once_with(proc)

    async def test_steer_while_auto_review_is_waiting(self):
        from harness.loop import interrupt
        ctx = self.auto_context()
        started = asyncio.Event()

        async def stall(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        ctx.llm.complete = stall
        task = asyncio.create_task(collect(run_turn(ctx, "write", approval_mode="auto")))
        await asyncio.wait_for(started.wait(), 3)
        interrupt.steer(ctx, "不要写文件")
        events = await asyncio.wait_for(task, 3)
        self.assertFalse(any(e.type == ev.TOOL_APPROVAL for e in events))
        self.assertFalse(Path(ctx.workspace.resolve("notes.txt")).exists())
        self.assertEqual(ctx.llm.requests, 2)

    async def test_esc_then_enter_starts_separate_turn(self):
        from ui.repl import HarnessRepl
        from unittest.mock import Mock
        ctx, _, task, _ = await self.stalled()
        ui = object.__new__(HarnessRepl)
        ui.state = Mock(hctx=ctx, session_id=ctx.session_id)
        ui.state.refresh_derived.side_effect = lambda: ctx.store.read(ctx.session_id)
        ui._interrupt_requested = False
        ui._next_inputs = []
        ui._buffer = Mock(complete_state=None, text="replacement")
        ui._buffer.reset.side_effect = lambda: setattr(ui._buffer, "text", "")
        ui._task = task
        ui.app = Mock()
        ui.app.create_background_task.side_effect = asyncio.create_task
        ui._handle_input = lambda text: collect(run_turn(ctx, text))
        with redirect_stdout(io.StringIO()):
            ui._request_interrupt()
            ui._on_enter()
            await ui._run_foreground(task)
            await ui._task
        log = ctx.store.read(ctx.session_id)
        self.assertEqual([e.data["outcome"] for e in log if e.type == ev.TURN_END],
                         ["interrupted", "complete"])
        self.assertFalse(any(e.type == ev.USER_STEER for e in log))

    async def test_status_updates_with_batched_turn_markers(self):
        ctx = self.context()
        with self.assertRaises(ConflictError):
            ctx.store.append(ctx.session_id, ev.TOOL_APPROVAL, {})
        owner = ctx.store.begin_turn(ctx.session_id, "test")[-1]
        approval = ctx.store.append_many(ctx.session_id, [(ev.STEP_END, {}), (ev.TOOL_APPROVAL, {
            "name": "write", "tool_call_id": "batch",
        })])[-1]
        self.assertEqual(manager.get_owned(ctx.session_id, 1).status, "awaiting_approval")
        ctx.store.claim_approval(ctx.session_id, approval.seq, False)
        with self.assertRaises(ConflictError):
            ctx.store.append_many(ctx.session_id, [(ev.TURN_END, {"outcome": "complete"})], runner_seq=owner.seq)
        ctx.store.append_many(ctx.session_id, [(ev.TURN_END, {"outcome":"error"}), (ev.AGENT_ERROR, {})])
        self.assertEqual(manager.get_owned(ctx.session_id, 1).status, "error")

    async def test_duplicate_approval_and_new_turn_guard(self):
        hctx = self.context(LLMResult(tool_calls=[call("same")]), LLMResult(content="done"))
        approval = await self.pause(hctx)
        with self.assertRaises(ConflictError):
            await collect(run_turn(hctx, "start a different turn"))
        events = await collect(resume_turn(hctx, approval.seq, True))
        self.assertEqual(events[0].type, ev.TOOL_APPROVAL_DECISION)
        self.assertEqual(events[-1].type, ev.TURN_END)
        self.assertEqual(manager.get_owned(hctx.session_id, 1).status, "idle")
        with self.assertRaises(ConflictError):
            await collect(resume_turn(hctx, approval.seq, True))
        self.assertEqual(self.executions, 1)

    async def test_concurrent_approvals_use_independent_connections(self):
        hctx = self.context(LLMResult(tool_calls=[call("same")]), LLMResult(content="done"))
        approval = await self.pause(hctx)
        barrier = Barrier(2, timeout=5)

        def approve():
            # A separate session factory call per thread simulates two clients.
            contender = replace(hctx, store=SqliteSessionStore())
            barrier.wait()
            return asyncio.run(collect(resume_turn(contender, approval.seq, True)))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = await asyncio.gather(
                *(asyncio.wrap_future(pool.submit(approve)) for _ in range(2)),
                return_exceptions=True,
            )
        self.assertEqual(sum(isinstance(item, ConflictError) for item in results), 1, results)
        self.assertEqual(sum(isinstance(item, list) for item in results), 1, results)
        self.assertEqual(self.executions, 1)

    async def test_deny_consumes_approval_without_tool_execution(self):
        hctx = self.context(LLMResult(tool_calls=[call("same")]), LLMResult(content="denied"))
        approval = await self.pause(hctx)
        events = await collect(resume_turn(hctx, approval.seq, False))
        self.assertTrue(events[1].data["denied"])
        with self.assertRaises(ConflictError):
            await collect(resume_turn(hctx, approval.seq, True))
        self.assertEqual(self.executions, 0)

    async def test_historical_tool_call_was_never_approved(self):
        hctx = self.context(
            LLMResult(tool_calls=[call("auto")]), LLMResult(content="done"), verdict=ALLOW,
        )
        events = await collect(run_turn(hctx, "already allowed"))
        past_call = next(event for event in events if event.type == ev.TOOL_CALL)
        with self.assertRaises(ConflictError):
            await collect(resume_turn(hctx, past_call.seq, True))
        self.assertEqual(self.executions, 1)

    async def test_second_approval_pauses_same_step(self):
        hctx = self.context(
            LLMResult(tool_calls=[call("first"), call("second")]), LLMResult(content="done"),
        )
        first = await self.pause(hctx)
        events = await collect(resume_turn(hctx, first.seq, True))
        second = events[-1]
        self.assertEqual(second.type, ev.TOOL_APPROVAL)
        self.assertEqual(hctx.llm.requests, 1)
        with self.assertRaises(ConflictError):
            await collect(resume_turn(hctx, first.seq, True))
        await collect(resume_turn(hctx, second.seq, True))
        self.assertEqual(self.executions, 2)

    async def test_reused_provider_id_does_not_reuse_approval_or_result(self):
        hctx = self.context(
            LLMResult(tool_calls=[call("call_0")]),
            LLMResult(tool_calls=[call("call_0")]),
            LLMResult(content="done"),
        )
        first = await self.pause(hctx)
        second = (await collect(resume_turn(hctx, first.seq, True)))[-1]
        self.assertEqual(second.type, ev.TOOL_APPROVAL)
        with self.assertRaises(ConflictError):
            await collect(resume_turn(hctx, first.seq, True))
        await collect(resume_turn(hctx, second.seq, True))
        messages = derive_messages(hctx.store.read(hctx.session_id), "test")
        self.assertEqual(
            [message["content"] for message in messages if message["role"] == "tool"],
            ["execution 1", "execution 2"],
        )

    async def test_resume_keeps_step_budget(self):
        hctx = self.context(LLMResult(tool_calls=[call("same")]), max_steps=1)
        approval = await self.pause(hctx)
        events = await collect(resume_turn(hctx, approval.seq, True))
        self.assertEqual(hctx.llm.requests, 1)
        self.assertEqual(events[-1].data["outcome"], "error")
        self.assertEqual(self.executions, 1)

    async def test_step_checkpoint_keeps_intent_and_complete_pairs(self):
        from harness.session.compaction import maybe_compact, step_cut
        from harness.session.view import EventView
        ctx = self.context()
        ctx.llm.complete = AsyncMock(return_value=LLMResult(content="offline summary"))
        ctx.store.begin_turn(ctx.session_id, "original goal")
        for index in range(8):
            ctx.emit(ev.STEP_START, {"step": index})
            ctx.emit(ev.ASSISTANT_MESSAGE, {"tool_calls": [call(str(index)).to_wire()]})
            ctx.emit(ev.TOOL_RESULT, {"tool_call_id": str(index), "content": "x" * 2000})
            ctx.emit(ev.STEP_END, {})
        log = ctx.view.sync()
        incomplete = [event for event in log if event.data.get("tool_call_id") != "0"]
        self.assertEqual(step_cut(incomplete, -1), (-1, []))
        compacted = await maybe_compact(ctx, log, 500)
        messages = derive_messages(compacted, "test")
        self.assertEqual(messages[1]["content"], "original goal")
        self.assertEqual([item["tool_call_id"] for item in messages if item["role"] == "tool"],
                         ["4", "5", "6", "7"])
        ctx.emit(ev.TURN_END, {"outcome": "complete"})
        cold = EventView(ctx.store, ctx.session_id).sync()
        self.assertEqual(cold, ctx.view.sync())
        self.assertLess(len(cold), len(ctx.store.read(ctx.session_id)))
        self.assertEqual(derive_messages(cold, "test"), messages)

    async def test_incremental_projection_and_chunk_watermark(self):
        ctx = self.context(LLMResult(content="final"))
        await collect(run_turn(ctx, "start"))
        tail = ctx.emit(ev.ASSISTANT_CHUNK, {"delta": "unused"})
        events = ctx.view.sync()
        self.assertEqual(ctx.view.last_seq, tail.seq)
        self.assertNotIn(tail, events)
        ctx.emit(ev.USER_MESSAGE, {"content": "new"})
        self.assertEqual(derive_messages(ctx.view.sync(), "test"),
                         derive_messages(ctx.store.read(ctx.session_id), "test"))
        self.assertEqual(ctx.store.read_delta(ctx.session_id, ctx.view.last_seq), (tail.seq + 1, []))

    async def test_ui_refresh_uses_view_and_keeps_todos(self):
        from ui.commands import ReplState
        from harness.loop.jobs import JobRegistry
        ctx = self.context()
        state = ReplState(1, ctx.session_id, "standard", ctx, JobRegistry(ctx.session_id))
        ctx.store.begin_turn(ctx.session_id, "plan")
        todo = ctx.emit(ev.TOOL_CALL, {"name": "todo_write", "arguments": json.dumps({
            "todos": [{"content": "keep", "status": "pending"}],
        })})
        ctx.emit(ev.TURN_END, {"outcome": "complete"})
        ctx.emit(ev.COMPACTION_SUMMARY, {"summary": "plan", "covers_to_seq": todo.seq})
        with patch.object(ctx.store, "read", side_effect=AssertionError("full replay")):
            state.refresh_derived()
        self.assertEqual(state.todos[0]["content"], "keep")

    async def test_desktop_grant_manual_even_in_auto_and_revoked_on_end(self):
        ctx = self.context(LLMResult(tool_calls=[
            LLMToolCall("grant", "desktop_focus_window", '{"app":"chrome.exe","interaction":"takeover"}')
        ]), LLMResult(content="done"))
        spec = replace(ctx.tools.get("write"), name="desktop_focus_window", module="desktop",
                       source="mcp:desktop", validate_signature=False, parameters={"type": "object"})
        ctx.tools._specs[spec.name] = spec
        with patch.object(ctx.tools, "revoke_desktop") as revoke:
            events = await collect(run_turn(ctx, "open", approval_mode="auto"))
            self.assertEqual(events[-1].type, ev.TOOL_APPROVAL)
            self.assertIn("takeover", events[-1].data["reason"])
            revoke.assert_not_called()
            await collect(resume_turn(ctx, events[-1].seq, False))
            revoke.assert_called_once()

    async def test_lazy_discovery_resets_after_turn(self):
        from harness.mcp.protocol import MCPServerConfig
        from harness.mcp.provider import MCPToolProvider
        specs = [replace(self.context().tools.get("write"), name="docs__edit",
                         source="mcp:docs", module="docs")]
        configs = {name: MCPServerConfig(name=name) for name in ("desktop", "docs", "browser")}
        with patch("harness.tools.registry.settings.harness_mcp_enabled", True), patch.object(
            MCPToolProvider, "specs", return_value=specs
        ) as discover:
            ctx = self.context(LLMResult(tool_calls=[
                LLMToolCall("load", "mcp_discover", '{"server":"docs"}')
            ]), LLMResult(content="done"), verdict=ALLOW)
            ctx.tools = ToolRegistry(definition={"tools": ["mcp:*"]}, mcp_configs=configs)
            discover.assert_not_called()
            observed = []
            async for event in run_turn(ctx, "load docs"):
                if event.type == ev.TOOL_RESULT:
                    observed.append("docs__edit" in ctx.tools)
            self.assertEqual(observed, [True])
            discover.assert_called_once()
            # Active MCP schemas persist across turns (LRU-bounded) to preserve prompt prefix cache.
            self.assertIn("docs__edit", ctx.tools)
            self.assertFalse(next(item["deferred"] for item in ctx.tools.mcp_status() if item["name"] == "docs"))
            # Explicit reset_discovery still unloads all discovered servers cleanly.
            ctx.tools.reset_discovery()
            self.assertNotIn("docs__edit", ctx.tools)
            self.assertTrue(all(item["deferred"] for item in ctx.tools.mcp_status()))

    async def test_approval_terminal_is_scoped_to_one_resumed_action(self):
        from harness.mcp.provider import MCPToolProvider
        from harness.mcp.protocol import MCPServerConfig
        from unittest.mock import Mock
        client = Mock()
        client.list_tools_sync.return_value = [{
            "name": "desktop_click", "inputSchema": {"type": "object"},
            "annotations": {"readOnlyHint": False},
        }]
        client.call_tool = AsyncMock(return_value={"content": [{"type": "text", "text": "{}"}]})
        provider = MCPToolProvider(MCPServerConfig(name="desktop"), client=client)
        ctx = self.context(LLMResult(tool_calls=[LLMToolCall("first", "desktop_click", "{}")]),
                           LLMResult(content="done"))
        ctx.tools = ToolRegistry(definition={"tools": ["desktop_click"]}, providers=[provider])
        approval = await self.pause(ctx)
        await collect(resume_turn(ctx, approval.seq, True, terminal=(77, 35)))
        client.call_tool.assert_awaited_once_with("desktop_click", {"_approval_terminal": (77, 35)})
        self.assertIsNone(ctx.tool_context.approval_terminal)
        await provider.specs()[0].handler(ctx.tool_context, _approval_terminal=(78, 36))
        client.call_tool.assert_awaited_with("desktop_click", {})

    async def test_early_close_and_failure_settle(self):
        ctx = self.context()
        stream = run_turn(ctx, "start")
        await anext(stream)
        await stream.aclose()
        self.assertEqual(manager.get_owned(ctx.session_id, 1).status, "idle")
        with self.assertRaises(RuntimeError):
            await collect(run_turn(ctx, "unexpected exception"))
        self.assertEqual(manager.get_owned(ctx.session_id, 1).status, "error")

    async def test_last_step_steering(self):
        from harness.loop import interrupt
        ctx = self.context(max_steps=1)

        async def stream(messages, tools):
            self.assertTrue(interrupt.steer(ctx, "correction"))
            yield LLMDelta(content="partial")

        ctx.llm.stream = stream
        await collect(run_turn(ctx, "original"))
        messages = derive_messages(ctx.store.read(ctx.session_id), "test")
        self.assertEqual(messages[-1]["content"], "correction")

    async def test_incomplete_stream_never_dispatches(self):
        for chunk in [{"error": {"message": "failed"}}, {"choices": [
            {"delta": {"tool_calls": [call("partial").to_wire()]}}
        ]}]:
            ctx = self.context()
            ctx.llm = OpenAICompatibleAdapter(dict(format="openai", model="test", key="fake", url="https://example.test"))
            def respond(request):
                return httpx.Response(200, text="data: " + json.dumps(chunk) + "\n\n")
            client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            with patch("harness.llm.openai_compatible.httpx.AsyncClient", return_value=client):
                events = await collect(run_turn(ctx, "test"))
            self.assertFalse(any(event.type == ev.TOOL_CALL for event in events))
            self.assertEqual(events[-1].data["outcome"], "error")

    async def test_crash_window_keeps_decision_consumed(self):
        hctx = self.context(LLMResult(tool_calls=[call("same")]))
        approval = await self.pause(hctx)
        events = resume_turn(hctx, approval.seq, True)
        self.assertEqual((await anext(events)).type, ev.TOOL_APPROVAL_DECISION)
        await events.aclose()
        with self.assertRaises(ConflictError):
            await collect(resume_turn(hctx, approval.seq, True))
        self.assertEqual(self.executions, 0)

    async def test_abort_turn_recovers_after_worker_exits_without_tool_result(self):
        import cli

        hctx = self.context()
        script = """
import sys
from harness import events as ev
from harness.session.sqlite_store import SqliteSessionStore
store = SqliteSessionStore()
sid = sys.argv[1]
store.begin_turn(sid, "create notes.txt", approval_mode="auto")
arguments = '{"path":"notes.txt","content":"approved"}'
store.append(sid, ev.ASSISTANT_MESSAGE, {"tool_calls": [
    {"id":"write-1","function":{"name":"write","arguments":arguments}}
]})
call = store.append(sid, ev.TOOL_CALL, {"tool_call_id":"write-1","name":"write","arguments":arguments})
store.append(sid, ev.TOOL_AUTO_REVIEW, {"tool_call_seq":call.seq,"verdict":"allow"})
"""
        worker = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-B", "-c", script, hctx.session_id],
            cwd=Path(__file__).resolve().parents[1] / "backend",
            capture_output=True, check=True, timeout=10,
        )
        self.assertEqual(worker.returncode, 0)
        log = hctx.store.read(hctx.session_id)
        running_seq = next(e.seq for e in log if e.type == ev.TURN_START)
        self.assertEqual(manager.get_owned(hctx.session_id, 1).status, "running")
        with self.assertRaises(ConflictError):
            hctx.store.begin_turn(hctx.session_id, "continue")
        with self.assertRaises(ConflictError):
            hctx.store.abort_turn(hctx.session_id, log[-1].seq)

        output = io.StringIO()
        with patch.object(sys, "argv", ["cli.py", "abort-turn", hctx.session_id, str(running_seq)]):
            with redirect_stdout(output):
                self.assertEqual(await cli.main(), 0)
        self.assertIn("可能已经发生", output.getvalue())
        recovered = hctx.store.read(hctx.session_id)
        ended = recovered[-1]
        self.assertEqual(ended.type, ev.TURN_END)
        self.assertEqual(ended.data["recovery"], "runner_exited")
        self.assertEqual(manager.get_owned(hctx.session_id, 1).status, "error")
        self.assertFalse(any(e.type == ev.TOOL_RESULT for e in recovered))
        self.assertFalse(Path(hctx.workspace.resolve("notes.txt")).exists())
        self.assertIn("执行结果未知", next(
            m["content"] for m in derive_messages(recovered, "test") if m["role"] == "tool"
        ))
        with self.assertRaises(ConflictError):
            hctx.store.abort_turn(hctx.session_id, running_seq)
        self.assertEqual(hctx.store.begin_turn(hctx.session_id, "check actual state")[-1].type, ev.TURN_START)

    async def test_abort_turn_refuses_live_runner_and_pending_approval(self):
        hctx = self.context()
        running = hctx.store.begin_turn(hctx.session_id, "active")[-1]
        with self.assertRaisesRegex(ConflictError, "仍在运行"):
            hctx.store.abort_turn(hctx.session_id, running.seq, confirm_inactive=True)
        self.assertEqual(hctx.store.read(hctx.session_id)[-1], running)

        paused = self.context(LLMResult(tool_calls=[call("pending")]))
        approval = await self.pause(paused)
        with self.assertRaisesRegex(ConflictError, "待审批"):
            paused.store.abort_turn(paused.session_id, approval.seq)
        self.assertEqual(manager.get_owned(paused.session_id, 1).status, "awaiting_approval")

    async def test_abort_turn_uses_latest_manual_approval_runner(self):
        hctx = self.context(LLMResult(tool_calls=[call("pending")]))
        approval = await self.pause(hctx)
        script = (
            "import sys\n"
            "from harness.session.sqlite_store import SqliteSessionStore\n"
            "SqliteSessionStore().claim_approval(sys.argv[1], int(sys.argv[2]), True)\n"
        )
        await asyncio.to_thread(
            subprocess.run, [sys.executable, "-B", "-c", script, hctx.session_id, str(approval.seq)],
            cwd=Path(__file__).resolve().parents[1] / "backend",
            capture_output=True, check=True, timeout=10,
        )
        log = hctx.store.read(hctx.session_id)
        start = next(e for e in log if e.type == ev.TURN_START)
        decision = log[-1]
        self.assertEqual(decision.type, ev.TOOL_APPROVAL_DECISION)
        self.assertNotEqual(start.data["runner"]["pid"], decision.data["runner"]["pid"])
        with self.assertRaisesRegex(ConflictError, "运行标记已变更"):
            hctx.store.abort_turn(hctx.session_id, start.seq)
        ended = hctx.store.abort_turn(hctx.session_id, decision.seq)
        self.assertEqual(ended.type, ev.TURN_END)
        with self.assertRaises(ConflictError):
            hctx.store.claim_approval(hctx.session_id, approval.seq, True)

    async def test_abort_turn_legacy_requires_explicit_confirmation(self):
        hctx = self.context()
        marker = hctx.store.append(hctx.session_id, ev.TURN_START, {})
        with self.assertRaisesRegex(ConflictError, "--confirm-inactive"):
            hctx.store.abort_turn(hctx.session_id, marker.seq)
        ended = hctx.store.abort_turn(hctx.session_id, marker.seq, confirm_inactive=True)
        self.assertEqual(ended.data["recovery"], "legacy_operator_confirmed")

    async def test_changed_policy_can_deny_previously_requested_tool(self):
        hctx = self.context(LLMResult(tool_calls=[call("same")]), LLMResult(content="done"))
        approval = await self.pause(hctx)
        self.verdict = DENY
        events = await collect(resume_turn(hctx, approval.seq, True))
        self.assertTrue(events[1].data["is_error"])
        self.assertEqual(self.executions, 0)

    async def test_legacy_approval_with_result_cannot_be_replayed(self):
        hctx = self.context(LLMResult(tool_calls=[call("same")]))
        approval = await self.pause(hctx)
        hctx.store.append(hctx.session_id, ev.TOOL_RESULT, {
            "tool_call_id": approval.data["tool_call_id"], "content": "legacy result",
        })
        with self.assertRaises(ConflictError):
            await collect(resume_turn(hctx, approval.seq, True))
        self.assertEqual(self.executions, 0)

    async def test_cli_exposes_sequence_and_rejects_retry(self):
        import cli

        hctx = self.context(LLMResult(tool_calls=[call("same")]), LLMResult(content="done"))
        output = io.StringIO()
        with patch.object(cli, "build_context", return_value=hctx), redirect_stdout(output):
            with patch.object(sys, "argv", ["cli.py", "chat", "--session", hctx.session_id, "write"]):
                self.assertEqual(await cli.main(), 0)
            approval = hctx.store.read(hctx.session_id)[-1]
            self.assertIn(f"approve {hctx.session_id} {approval.seq}", output.getvalue())
            with patch.object(sys, "argv", ["cli.py", "approve", hctx.session_id, str(approval.seq)]):
                self.assertEqual(await cli.main(), 0)
                with self.assertRaises(ConflictError):
                    await cli.main()
        self.assertEqual(self.executions, 1)

    async def test_migrated_packaged_skill_loads_into_workspace(self):
        from harness.context import compose_prompt

        hctx = self.context()
        registry = ToolRegistry("standard")
        prompt = compose_prompt(registry)
        self.assertIn("可用技能", prompt)
        self.assertIn("pptx", prompt)
        self.assertNotIn("build_deck.py", prompt)
        content, is_error = await registry.execute("load_skill", '{"name":"pptx"}', hctx.tool_context)
        self.assertFalse(is_error, content)
        self.assertIn("build_deck.py", content)
        self.assertTrue(Path(hctx.workspace.resolve(".skills/pptx/scripts/build_deck.py")).is_file())

    def auto_context(self, review=None, *, verdict=ASK, requested=None):
        requested = requested or call("write-1")
        hctx = self.context(LLMResult(tool_calls=[requested]), LLMResult(content="done"),
                            verdict=verdict)
        hctx.tools = ToolRegistry(definition={"tools": [requested.name]})
        hctx.llm.model = "test-review-model"
        hctx.llm.complete = AsyncMock(return_value=review or LLMResult(
            content='{"verdict":"allow","reason":"用户明确要求创建该文件"}',
        ))
        return hctx

    async def test_tool_failure_limit_and_new_turn_reset(self):
        def request(i):
            return LLMResult(tool_calls=[LLMToolCall(str(i), "write", json.dumps({"path": f"note{i}.txt", "content": "demo"}))])
        ctx = self.context(*(request(i) for i in (1, 2, 3, 3, 3)), verdict=ALLOW)
        from harness.tools.base import ToolResult
        attempts = []

        async def handler(ctx, path, content):
            attempts.append(path)
            return ToolResult("not found", is_error=True)

        ctx.tools._specs["write"] = replace(ctx.tools.get("write"), handler=handler)
        first = await collect(run_turn(ctx, "first"))
        second = await collect(run_turn(ctx, "second"))
        for log, count in [(first, 3), (second, 2)]:
            results = [e.data for e in log if e.type == ev.TOOL_RESULT]
            self.assertEqual(len(results), count)
            self.assertTrue(results[-1]["stops_turn"])
            self.assertFalse(results[0]["stops_turn"])
        self.assertEqual(attempts, ["note1.txt", "note2.txt", "note3.txt", "note3.txt"])

    def test_thinking_switch_is_provider_scoped(self):
        from harness.llm.openai_compatible import OpenAICompatibleAdapter
        from core.providers import provider_config
        for stream in (True, False):
            for enabled in (True, False):
                cfg = dict(provider_config("deepseek"), thinking=enabled)
                payload = OpenAICompatibleAdapter(cfg)._payload([], [], stream)
                self.assertEqual(payload["thinking"]["type"], "enabled" if enabled else "disabled")
            other = OpenAICompatibleAdapter(provider_config("openai"))
            self.assertNotIn("thinking", other._payload([], [], stream))

    async def test_paste_shortcuts_and_standalone_escape(self):
        from prompt_toolkit.key_binding.key_processor import KeyProcessor, KeyPress
        from prompt_toolkit.keys import Keys
        from unittest.mock import Mock
        from ui.repl import HarnessRepl

        ui = Mock(_task=None, _images=[b"draft"])
        keys = KeyProcessor(HarnessRepl._build_key_bindings(ui))
        keys.feed_multiple([KeyPress(Keys.ControlV), KeyPress(Keys.Escape), KeyPress("v")])
        keys.process_keys()
        self.assertEqual(ui._paste.call_count, 2)
        ui._buffer.reset.assert_not_called()
        keys.feed(KeyPress(Keys.Escape))
        keys.feed(KeyPress(Keys.Enter))
        keys.process_keys()
        ui._buffer.reset.assert_called_once()
        self.assertFalse(ui._images)

    async def test_clipboard_submission_replays_from_workspace_without_inline_sqlite_data(self):
        from PIL import Image
        from harness.attachments import AttachmentStore, BinaryContent, clipboard_png
        from harness.tools.lifecycle import model_input
        from ui.repl import HarnessRepl
        from unittest.mock import Mock
        ctx = self.context(LLMResult(content="ok"))
        state = Mock(hctx=ctx, session_id=ctx.session_id, user_id=1)
        state.consume_approval_mode_for_turn.return_value = "manual"
        with patch.object(HarnessRepl, "_build_app", return_value=Mock()):
            ui = HarnessRepl(state)
        ui._build_key_bindings()
        ui.app.create_background_task.side_effect = asyncio.create_task
        ui._buffer = Mock(complete_state=None, text="")
        data = clipboard_png(Image.new("RGB", (4, 4), "red"))
        with patch("ui.repl.read_clipboard", side_effect=["one\r\ntwo", data, data]):
            ui._paste()
            ui._buffer.insert_text.assert_called_once_with("one\ntwo")
            ui._paste()
            ui._paste()
        folder = Path(ctx.workspace.root) / ".polyme" / "attachments"
        self.assertFalse(folder.exists())
        with redirect_stdout(io.StringIO()):
            ui._on_enter()
            await ui._task
        self.assertEqual(len(list(folder.glob("*.png"))), 1)
        log = ctx.store.read(ctx.session_id)
        self.assertNotIn("base64", json.dumps([e.data for e in log]))
        self.assertEqual(log[-1].data["outcome"], "complete")
        ref = next(e for e in log if e.type == ev.USER_MESSAGE).data["attachments"][0]
        self.assertEqual(AttachmentStore(ctx.workspace).load(ref).data, data)
        messages, _ = model_input(ctx, log)
        self.assertEqual(sum(isinstance(p, BinaryContent) for p in messages[1]["content"]), 2)
        model = OpenAICompatibleAdapter({"format": "openai", "model": "test"})
        payload = model._payload(messages, None, True)
        self.assertIn("data:image/png;base64,", json.dumps(payload))
        for text in ("next", "later"):
            ctx.store.append(ctx.session_id, ev.USER_MESSAGE, {"content": text})
        older = model_input(ctx, ctx.store.read(ctx.session_id))[0][1]["content"]
        self.assertIsInstance(older, str)
        self.assertIn(ref["path"], older)
        Path(ctx.workspace.resolve(ref["path"])).write_bytes(b"changed")
        self.assertIn("未发送", str(model_input(ctx, log)[0]))

    async def test_image_only_steering_restores_pixels(self):
        from PIL import Image
        from harness.attachments import AttachmentStore, clipboard_png
        from harness.loop import interrupt
        ctx, _, task, seen = await self.stalled()
        data = clipboard_png(Image.new("RGB", (3, 3)))
        ref = AttachmentStore(ctx.workspace).save_clipboard(data)
        self.assertTrue(interrupt.steer(ctx, "", [ref]))
        await asyncio.wait_for(task, 3)
        self.assertEqual(seen[-1][-1]["content"][-1].data, data)
        log = ctx.store.read(ctx.session_id)
        self.assertEqual([e.data["attachments"] for e in log if "attachments" in e.data], [[ref], [ref]])

    async def test_view_image_transient_and_scoped(self):
        from PIL import Image
        from harness.tools.lifecycle import model_input
        ctx = self.auto_context(requested=LLMToolCall("v", "view_image", '{"path":"source.jpg"}'), verdict=ALLOW)
        Image.new("RGB", (3, 2)).save(ctx.workspace.resolve("source.jpg"))
        await collect(run_turn(ctx, "查看图片"))
        log = ctx.store.read(ctx.session_id)
        messages, _ = model_input(ctx, log)
        self.assertEqual([msg["role"] for msg in messages[-3:]], ["tool", "user", "assistant"])
        self.assertEqual(messages[-2]["content"][-1].media_type, "image/jpeg")
        self.assertFalse(Path(ctx.workspace.resolve(".polyme")).exists())
        for path in ("../source.jpg", "bad.png"):
            Path(ctx.workspace.resolve("bad.png")).write_bytes(b"bad")
            result = await ctx.tools.execute_result("view_image", json.dumps({"path": path}), ctx.tool_context)
            self.assertTrue(result.is_error)

    def test_reviewer_config_selects_its_own_key_and_model(self):
        from harness.llm.registry import build_reviewer, settings
        with patch.multiple(settings, harness_reviewer_model="", harness_reviewer_provider="openai",
                            openai_api_key="provider-key", harness_reviewer_api_key="review-key"):
            self.assertIsNone(build_reviewer())
            settings.harness_reviewer_model = "fast"
            reviewer = build_reviewer()
            self.assertEqual(reviewer.model, "fast")
            self.assertEqual(reviewer._cfg["url"], settings.openai_api_url)
            self.assertEqual(reviewer._cfg["key"], "review-key")

    async def test_visual_review_stays_with_main_model(self):
        from harness.tools.auto_review import ReviewAction
        from unittest.mock import Mock
        ctx = self.auto_context(LLMResult(content='{"verdict":"ask","reason":"核对目标"}'))
        ctx.reviewer = Mock(model="fast", complete=AsyncMock())
        action = ReviewAction({"action": "click"}, image="data:image/png;base64,AAA")
        with patch("harness.tools.lifecycle.prepare_action", AsyncMock(return_value=action)):
            events = await collect(run_turn(ctx, "核对目标", approval_mode="auto"))
        ctx.reviewer.complete.assert_not_awaited()
        self.assertIn(action.image, str(ctx.llm.complete.call_args))
        audit = next(e.data for e in events if e.type == ev.TOOL_AUTO_REVIEW)
        self.assertEqual(audit["review_route"], "main")
        self.assertNotIn(action.image, str(audit))

    async def test_dedicated_reviewer_routes_text_without_pixels_and_times_out(self):
        from PIL import Image
        from harness.attachments import AttachmentStore, clipboard_png
        from harness.llm.registry import settings
        from unittest.mock import Mock
        for timeout in (False, True):
            ctx = self.auto_context()
            ctx.reviewer = Mock(model="fast")
            ctx.reviewer.complete = AsyncMock(return_value=LLMResult(content='{"verdict":"allow","reason":"ok"}'))
            if timeout:
                async def stalled_review(*args, **kwargs):
                    await asyncio.Event().wait()
                ctx.reviewer.complete.side_effect = stalled_review
            ref = AttachmentStore(ctx.workspace).save_clipboard(clipboard_png(Image.new("RGB", (1, 1))))
            with patch.object(settings, "harness_reviewer_timeout_seconds", 0.05):
                events = await collect(run_turn(ctx, "创建 notes.txt", approval_mode="auto", attachments=[ref]))
            audit = next(e.data for e in events if e.type == ev.TOOL_AUTO_REVIEW)
            self.assertEqual(audit["review_model"], "fast")
            self.assertEqual(audit["review_status"], "timeout" if timeout else "completed")
            self.assertEqual(events[-1].type, ev.TOOL_APPROVAL if timeout else ev.TURN_END)
            ctx.llm.complete.assert_not_awaited()
            body = json.dumps(ctx.reviewer.complete.call_args.args[0])
            self.assertNotIn(ref["sha256"], body)
            self.assertNotIn("image_url", body)

    async def test_auto_review_sends_only_current_request_and_file_facts(self):
        hctx = self.auto_context()
        hctx.store.append(hctx.session_id, ev.USER_MESSAGE, {"content": "earlier unrelated request"})
        hctx.store.append(hctx.session_id, ev.ASSISTANT_MESSAGE, {"content": "prior model narrative"})
        hctx.store.append(hctx.session_id, ev.TOOL_RESULT, {"content": "untrusted file contents"})

        user_request = "创建 notes.txt，内容用简短的英文确认。"
        bodies = []

        def respond(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{
                "finish_reason": "stop",
                "message": {"content": '{"verdict":"allow","reason":"用户要求创建该文件"}'},
            }]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        reviewer = OpenAICompatibleAdapter({
            "url": "https://example.test/v1/chat/completions",
            "format": "openai", "model": hctx.llm.model, "key": "fake",
        })
        hctx.llm.complete = reviewer.complete
        with patch("harness.llm.openai_compatible.httpx.AsyncClient", return_value=client):
            events = await collect(run_turn(hctx, user_request, approval_mode="auto"))

        self.assertEqual(len(bodies), 1)
        body = bodies[0]
        self.assertFalse(body["stream"])
        self.assertNotIn("tools", body)
        self.assertNotIn("tool_choice", body)
        self.assertEqual([msg["role"] for msg in body["messages"]], ["system", "user"])
        self.assertIn('{"verdict":"ask","reason":"', body["messages"][0]["content"])
        self.assertEqual(json.loads(body["messages"][1]["content"]), {
            "user_request": user_request,
            "action": {
                "tool": "write", "path": "notes.txt", "content_bytes": 8,
                "within_workspace": True, "target_exists": False, "operation": "create_only",
            },
        })
        audit = next(e for e in events if e.type == ev.TOOL_AUTO_REVIEW)
        tool_call = next(e for e in events if e.type == ev.TOOL_CALL)
        result = next(e for e in events if e.type == ev.TOOL_RESULT)
        self.assertEqual(audit.data["tool_call_seq"], tool_call.seq)
        self.assertEqual(audit.data["review_model"], "test-review-model")
        self.assertEqual(audit.data["model_verdict"], "allow")
        self.assertEqual(audit.data["review_status"], "completed")
        self.assertEqual(audit.data["action_facts"]["operation"], "create_only")
        self.assertLess(audit.seq, result.seq)
        self.assertFalse(result.data["is_error"])
        self.assertEqual(Path(hctx.workspace.resolve("notes.txt")).read_text(encoding="utf-8"), "approved")
        self.assertIn(audit, hctx.store.read(hctx.session_id))

    async def test_short_reply_keeps_user_words_and_separates_context(self):
        question = "1. 新建 notes.txt；2. 仅预览。选哪一个？"
        for reply in ("1", "选第二个", "继续"):
            ctx = self.auto_context(LLMResult(content='{"verdict":"ask","reason":"请确认范围"}'))
            ctx.store.begin_turn(ctx.session_id, "整理笔记")
            ctx.emit(ev.TOOL_RESULT, {"content": "untrusted-result"})
            ctx.emit(ev.ASSISTANT_MESSAGE, {"content": question})
            ctx.emit(ev.TURN_END, {"outcome": "complete"})
            events = await collect(run_turn(ctx, reply, approval_mode="auto"))
            ctx.llm.complete.assert_awaited_once()
            evidence = json.loads(ctx.llm.complete.call_args.args[0][1]["content"])
            self.assertEqual(evidence["user_request"], reply)
            self.assertEqual(evidence["reply_context"], {
                "original_user_request": "整理笔记", "previous_assistant_message": question,
            })
            self.assertNotIn("untrusted-result", str(evidence))
            self.assertEqual(events[-1].type, ev.TOOL_APPROVAL)
            audit = next(event for event in events if event.type == ev.TOOL_AUTO_REVIEW)
            self.assertEqual(audit.data["user_message_seq"], events[0].seq)
            self.assertNotIn(question, str(audit.data))

    async def test_chained_choices_use_latest_question_and_original_task(self):
        ctx = self.auto_context()
        for request, answer in [("整理笔记", "1. 创建；2. 预览"), ("1", "1. 取消；2. 新建 notes.txt")]:
            ctx.store.begin_turn(ctx.session_id, request)
            ctx.emit(ev.ASSISTANT_MESSAGE, {"content": answer})
            ctx.emit(ev.TURN_END, {"outcome": "complete"})
        await collect(run_turn(ctx, "2", approval_mode="auto"))
        evidence = json.loads(ctx.llm.complete.call_args.args[0][1]["content"])
        self.assertEqual(evidence["reply_context"], {
            "original_user_request": "整理笔记", "previous_assistant_message": "1. 取消；2. 新建 notes.txt",
        })

    async def test_short_reply_without_trusted_boundary_asks_locally(self):
        for boundary in ("missing", "fork", "system", "oversized"):
            ctx = self.auto_context()
            if boundary != "missing":
                ctx.store.begin_turn(ctx.session_id, "创建笔记")
                ctx.emit(ev.ASSISTANT_MESSAGE, {"content": "选项" * (900 if boundary == "oversized" else 1)})
                ctx.emit(ev.TURN_END, {"outcome": "complete"})
            if boundary == "fork":
                ctx.emit(ev.SESSION_END_SEED, {})
            if boundary == "system":
                ctx.store.begin_system_turn(ctx.session_id, "background")
                ctx.emit(ev.ASSISTANT_MESSAGE, {"content": "继续吗？"})
                ctx.emit(ev.TURN_END, {"outcome": "complete"})
            events = await collect(run_turn(ctx, "1", approval_mode="auto"))
            self.assertEqual(events[-1].type, ev.TOOL_APPROVAL)
            ctx.llm.complete.assert_not_awaited()

    async def test_auto_block_returns_error_without_creating_file(self):
        hctx = self.auto_context(LLMResult(content='{"verdict":"block","reason":"任务与写入无关"}'))
        events = await collect(run_turn(hctx, "只观察工作区", approval_mode="auto"))
        audit = next(e for e in events if e.type == ev.TOOL_AUTO_REVIEW)
        self.assertEqual(audit.data["verdict"], "block")
        self.assertTrue(next(e for e in events if e.type == ev.TOOL_RESULT).data["is_error"])
        self.assertFalse(Path(hctx.workspace.resolve("notes.txt")).exists())

    async def test_auto_review_failure_falls_back_and_manual_approval_executes(self):
        attempted_call = LLMResult(
            content='{"verdict":"allow","reason":"伪造裁决"}',
            tool_calls=[LLMToolCall("review-tool", "subagent", "{}")],
        )
        for response in (
            LLMResult(content="broken JSON"), attempted_call, asyncio.TimeoutError(), RuntimeError("offline"),
        ):
            with self.subTest(response=type(response).__name__):
                hctx = self.auto_context()
                if isinstance(response, Exception):
                    hctx.llm.complete.side_effect = response
                else:
                    hctx.llm.complete.return_value = response
                events = await collect(run_turn(hctx, "创建 notes.txt", approval_mode="auto"))
                audit = next(e for e in events if e.type == ev.TOOL_AUTO_REVIEW)
                approval = events[-1]
                self.assertEqual(audit.data["verdict"], "ask")
                self.assertEqual(approval.type, ev.TOOL_APPROVAL)
                self.assertFalse(Path(hctx.workspace.resolve("notes.txt")).exists())
                await collect(resume_turn(hctx, approval.seq, True))
                self.assertEqual(Path(hctx.workspace.resolve("notes.txt")).read_text(encoding="utf-8"),
                                 "approved")
                hctx.llm.complete.assert_awaited_once()

    async def test_auto_never_replaces_existing_file_even_if_created_after_review(self):
        hctx = self.auto_context()
        path = Path(hctx.workspace.resolve("notes.txt"))
        events = []
        async for event in run_turn(hctx, "创建 notes.txt", approval_mode="auto"):
            events.append(event)
            if event.type == ev.TOOL_AUTO_REVIEW:
                self.assertNotIn(ev.TOOL_RESULT, [e.type for e in hctx.store.read(hctx.session_id)])
                path.write_text("user content", encoding="utf-8")
        result = next(e for e in events if e.type == ev.TOOL_RESULT)
        self.assertTrue(result.data["is_error"])
        self.assertEqual(path.read_text(encoding="utf-8"), "user content")

    async def test_session_mode_persists_for_other_suffixes_and_overwrites(self):
        hctx = self.auto_context()
        await collect(run_turn(hctx, "创建 notes.txt", approval_mode="auto"))
        next_call = LLMToolCall("write-2", "write", '{"path":"data.json","content":"{}"}')
        overwrite = LLMToolCall("write-3", "write", '{"path":"notes.txt","content":"replacement"}')
        fresh_model = ScriptedModel(
            LLMResult(tool_calls=[next_call]), LLMResult(content="done"),
            LLMResult(tool_calls=[overwrite]), LLMResult(content="done"),
        )
        fresh_model.complete = AsyncMock(return_value=hctx.llm.complete.return_value)
        fresh_context = replace(hctx, llm=fresh_model, store=SqliteSessionStore())
        events = await collect(run_turn(fresh_context, "新建 data.json"))
        self.assertIn(ev.TOOL_AUTO_REVIEW, [event.type for event in events])
        events = await collect(run_turn(fresh_context, "覆盖 notes.txt"))
        self.assertIn(ev.TOOL_AUTO_REVIEW, [event.type for event in events])
        self.assertNotIn(ev.TOOL_APPROVAL, [event.type for event in events])
        facts = json.loads(fresh_model.complete.call_args.args[0][-1]["content"])["action"]
        self.assertEqual(facts["operation"], "overwrite")
        self.assertEqual(Path(hctx.workspace.resolve("notes.txt")).read_text(encoding="utf-8"), "replacement")
        self.assertEqual(fresh_model.complete.await_count, 2)

    async def test_auto_edit_rechecks_file_after_audit(self):
        edit = LLMToolCall("edit-1", "edit", '{"path":"notes.txt","old_string":"before","new_string":"after"}')
        for changed in (False, True):
            with self.subTest(changed=changed):
                hctx = self.auto_context(requested=edit)
                path = Path(hctx.workspace.resolve("notes.txt"))
                path.write_text("before", encoding="utf-8")
                events = []
                async for event in run_turn(hctx, "把 notes.txt 的 before 改成 after", approval_mode="auto"):
                    events.append(event)
                    if changed and event.type == ev.TOOL_AUTO_REVIEW:
                        path.write_text("before, with user additions", encoding="utf-8")
                result = next(e for e in events if e.type == ev.TOOL_RESULT)
                self.assertEqual(result.data["is_error"], changed)
                self.assertEqual(path.read_text(encoding="utf-8"),
                                 "before, with user additions" if changed else "after")
                facts = json.loads(hctx.llm.complete.call_args.args[0][-1]["content"])["action"]
                self.assertEqual(facts["operation"], "edit")
                self.assertNotIn("old_string", facts)

    async def test_auto_shell_without_verified_scope_still_asks(self):
        shell = LLMToolCall("shell-1", "bash", '{"command":"local-status --summary"}')
        with patch("harness.tools.registry.settings.harness_shell_enabled", True):
            hctx = self.auto_context(requested=shell)
        events = await collect(run_turn(hctx, "查看运行状态", approval_mode="auto"))
        audit = next(e for e in events if e.type == ev.TOOL_AUTO_REVIEW)
        self.assertEqual(audit.data["verdict"], "ask")
        self.assertEqual(audit.data["model_verdict"], "allow")
        self.assertEqual(audit.data["review_status"], "manual_required")
        self.assertEqual(events[-1].type, ev.TOOL_APPROVAL)
        hctx.llm.complete.assert_awaited_once()

    async def test_project_runtime_restore_fork_and_delete(self):
        from harness.context import build_context
        from harness.runtime import RuntimeProfile
        from core.errors import ValidationError
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, HARNESS_RUNTIME="auto"):
            file = Path(root) / "keep.txt"
            file.write_text("real project")
            profile = RuntimeProfile.local(root)
            row = manager.create(1, "standard", runtime=profile)
            with patch("harness.context.build_adapter", return_value=ScriptedModel()), \
                    patch("harness.context.settings.harness_desktop_enabled", False), \
                    patch("harness.context.settings.harness_shell_enabled", None):
                ctx = build_context(row.id, "standard", local_allowed=True)
                self.assertEqual(Path(ctx.workspace.root), Path(root).resolve())
                self.assertIn("bash", ctx.tools)
                self.assertEqual(ctx.workspace.resolve("keep.txt"), str(file.resolve()))
                with self.assertRaises(ValidationError):
                    ctx.workspace.resolve(".env")
                with self.assertRaises(ValidationError):
                    ctx.workspace.resolve("../outside")
                with self.assertRaises(ValidationError):
                    build_context(row.id, "standard")
                with patch.dict(os.environ, HARNESS_RUNTIME="cloud"):
                    with self.assertRaises(ValidationError):
                        build_context(row.id, "standard", local_allowed=True)
                fork = manager.fork(row.id, 1, ctx.store.read(row.id)[-1].seq)
                self.assertEqual(build_context(fork.id, "standard", local_allowed=True).workspace.root,
                                 ctx.workspace.root)
                manager.delete(fork.id, 1)
                manager.delete(row.id, 1)
                ctx.workspace.destroy()
                self.assertEqual(file.read_text(), "real project")

    async def test_delegation_and_executor_mismatch(self):
        from harness.runtime import RuntimeCapabilities
        caps = RuntimeCapabilities("host", True, True)
        ctx = self.context()
        registry = ToolRegistry(definition={"tools": ["bash", "write"]}, capabilities=caps.delegated())
        self.assertNotIn("bash", registry)
        self.assertFalse(caps.delegated().desktop)
        registry.restrict_to(frozenset())
        self.assertNotIn("write", registry)
        with patch("harness.tools.registry.settings.harness_shell_enabled", True):
            registry = ToolRegistry(definition={"tools": ["bash"]}, capabilities=caps)
            result = await registry.execute_result("bash", "{}", ctx.tool_context)
            self.assertTrue(result.denied)

    async def test_cloud_runtime_cannot_gain_native_shell_or_local_mcp(self):
        from harness.runtime import RuntimeProfile
        with patch("harness.tools.registry.settings.harness_shell_enabled", None), \
                patch("harness.tools.registry.settings.harness_desktop_enabled", True):
            cloud = ToolRegistry("standard", runtime=RuntimeProfile())
            self.assertNotIn("bash", cloud)
            self.assertNotIn("desktop_snapshot", cloud)

    async def test_local_shell_auto_requires_user_for_full_command(self):
        from harness.runtime import RuntimeProfile
        from harness.sandbox.process import LocalProcessSandbox
        from harness.context import build_hooks
        from harness.sandbox.base import ExecResult
        command = "Get-Location; Get-Date" if os.name == "nt" else "pwd; date"
        ctx = self.context(LLMResult(tool_calls=[LLMToolCall("s","bash", json.dumps({"command":command}))]),
                           LLMResult(content="done"))
        ctx.runtime = RuntimeProfile("local")
        with patch("harness.tools.registry.settings.harness_shell_enabled", None):
            ctx.tools = ToolRegistry("standard", runtime=ctx.runtime)
        ctx.hooks = build_hooks(native=True)
        ctx.tool_context.sandbox = LocalProcessSandbox(ctx.workspace)
        execute = AsyncMock(return_value=ExecResult(0, "ok", ""))
        ctx.tool_context.sandbox.run = execute
        events = await collect(run_turn(ctx, "检查", approval_mode="auto"))
        self.assertFalse(any(e.type == ev.TOOL_AUTO_REVIEW for e in events))
        approval = events[-1]
        self.assertEqual(approval.type, ev.TOOL_APPROVAL)
        self.assertEqual(approval.data["local_root"], ctx.workspace.root)
        execute.assert_not_awaited()
        completed = await collect(resume_turn(ctx, approval.seq, True))
        result = next(e.data for e in completed if e.type == ev.TOOL_RESULT)
        self.assertEqual(result["execution"]["exit_code"], 0)
        execute.assert_awaited_once_with(command, timeout=0)

    async def test_native_shell_output_exit_and_timeout(self):
        from harness.sandbox.process import LocalProcessSandbox
        from core.config import get_settings
        shell = LocalProcessSandbox(self.context().workspace)
        with patch.object(get_settings(), "harness_shell_max_output_bytes", 10):
            result = await shell.run('python -c "print(1234567890123)"')
            self.assertTrue(result.truncated, result)
            self.assertEqual(result.stdout, "1234567890")
        failure = await shell.run('python -c "import sys;sys.exit(7)"')
        self.assertEqual(failure.exit_code, 7, failure)
        timeout = await shell.run('python -c "import time;time.sleep(10)"', timeout=1)
        self.assertTrue(timeout.timed_out)

    async def test_native_shell_interrupt_cleans_child(self):
        from harness.sandbox.process import LocalProcessSandbox
        shell = LocalProcessSandbox(self.context().workspace)
        ready = Path(shell.root) / "ready"
        late = Path(shell.root) / "late"
        cmd = """python -c "import pathlib,time;pathlib.Path('ready').touch();time.sleep(1);pathlib.Path('late').touch()" """
        task = asyncio.create_task(shell.run(cmd))
        try:
            for _ in range(120):
                if ready.exists() or task.done():
                    break
                await asyncio.sleep(.05)
            self.assertTrue(ready.exists())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        await asyncio.sleep(1.1)
        self.assertFalse(late.exists())

    async def test_base_denial_never_calls_auto_review(self):
        hctx = self.auto_context(verdict=DENY)
        events = await collect(run_turn(hctx, "创建 notes.txt", approval_mode="auto"))
        hctx.llm.complete.assert_not_awaited()
        self.assertNotIn(ev.TOOL_AUTO_REVIEW, [event.type for event in events])

    async def test_desktop_granted_takeover_auto_allows_normal_and_guards_sensitive_and_stale(self):
        from unittest.mock import Mock
        from harness.context import build_hooks
        from harness.mcp.provider import MCPToolProvider
        from harness.mcp.protocol import MCPServerConfig

        client = Mock()
        client.list_tools_sync.return_value = [
            {"name": "desktop_focus_window", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
            {"name": "desktop_snapshot", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
            {"name": "desktop_click", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
            {"name": "desktop_key", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
        ]

        async def fake_call(name, kwargs):
            if name == "desktop_focus_window":
                return {"content": [{"type": "text", "text": json.dumps({"status": "focused", "interaction": "takeover"})}]}
            if name == "desktop_snapshot":
                return {"content": [{"type": "text", "text": json.dumps({
                    "snapshot_id": "snap-1",
                    "window": {"program": "Photoshop.exe", "title": "Canvas", "hwnd": "0x10"},
                    "controls": {"e1": {"role": "Button", "name": "新建"}, "e2": {"role": "Button", "name": "删除图层"}},
                })}]}
            if name == "desktop_click":
                return {"content": [{"type": "text", "text": json.dumps({"status": "ok", "snapshot_id": "snap-2"})}]}
            if name == "desktop_key":
                return {"content": [{"type": "text", "text": json.dumps({"status": "ok", "snapshot_id": "snap-3"})}]}
            raise AssertionError(f"unexpected tool {name}")

        client.call_tool = AsyncMock(side_effect=fake_call)
        provider = MCPToolProvider(MCPServerConfig(name="desktop"), client=client)

        ctx = self.context(
            LLMResult(tool_calls=[LLMToolCall("c1", "desktop_focus_window", '{"app":"Photoshop","interaction":"takeover"}')]),
            LLMResult(tool_calls=[LLMToolCall("c2", "desktop_snapshot", '{"mode":"hybrid"}')]),
            # Normal coordinate click -> auto-allowed via granted_takeover (advances snapshot_id to snap-2)
            LLMResult(tool_calls=[LLMToolCall("c3", "desktop_click", '{"snapshot_id":"snap-1","x":120,"y":240}')]),
            # Stale snapshot_id (reusing snap-1 after snap-2) -> rejected BEFORE approval prompt
            LLMResult(tool_calls=[LLMToolCall("c4", "desktop_click", '{"snapshot_id":"snap-1","x":10,"y":20}')]),
            # Sensitive shortcut CTRL+S with current snap-2 -> NOT auto-allowed by granted_takeover
            LLMResult(tool_calls=[LLMToolCall("c5", "desktop_key", '{"snapshot_id":"snap-2","keys":["CTRL","S"]}')]),
            LLMResult(content="done"),
        )
        ctx.llm.complete = AsyncMock(return_value=LLMResult(content='{"verdict":"ask","reason":"需确认保存"}'))
        ctx.hooks = build_hooks()
        ctx.tools = ToolRegistry(
            definition={"tools": ["desktop_focus_window", "desktop_snapshot", "desktop_click", "desktop_key"]},
            providers=[provider],
        )

        # 1. desktop_focus_window requires manual approval even in auto mode
        first_events = await collect(run_turn(ctx, "打开 Photoshop 随便画张图", approval_mode="auto"))
        focus_approval = first_events[-1]
        self.assertEqual(focus_approval.type, ev.TOOL_APPROVAL)
        self.assertEqual(focus_approval.data["name"], "desktop_focus_window")

        # 2. Approve focus -> snapshot runs -> normal click auto-allows -> stale click errors cleanly -> CTRL+S pauses for manual approval!
        resumed = await collect(resume_turn(ctx, focus_approval.seq, True))
        auto_reviews = [e for e in resumed if e.type == ev.TOOL_AUTO_REVIEW]
        self.assertEqual(len(auto_reviews), 2)
        # First auto-review: normal click locally allowed under granted_takeover
        self.assertEqual(auto_reviews[0].data["verdict"], "allow")
        self.assertEqual(auto_reviews[0].data["review_status"], "granted_takeover")
        self.assertEqual(auto_reviews[0].data["review_route"], "local")
        # Stale click rejected without emitting TOOL_APPROVAL
        stale_res = next(e for e in resumed if e.type == ev.TOOL_RESULT and e.data["tool_call_id"] == "c4")
        self.assertTrue(stale_res.data["is_error"])
        self.assertIn("快照已过期", stale_res.data["content"])
        # Second auto-review: CTRL+S sent to LLM reviewer and escalated to manual approval
        self.assertEqual(auto_reviews[1].data["verdict"], "ask")
        self.assertEqual(resumed[-1].type, ev.TOOL_APPROVAL)
        self.assertEqual(resumed[-1].data["name"], "desktop_key")
        ctx.llm.complete.assert_awaited_once()

        # Also verify sensitive control label ("删除图层") is never locally auto-allowed
        from harness.tools.lifecycle import _is_sensitive_desktop_action
        self.assertTrue(_is_sensitive_desktop_action("desktop_click", {"ref": "e2"}, ["删除图层"]))
        self.assertFalse(_is_sensitive_desktop_action("desktop_click", {"ref": "e1"}, ["新建"]))


if __name__ == "__main__":
    unittest.main()

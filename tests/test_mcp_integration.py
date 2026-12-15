"""End-to-end tests for MCP integration, multi-server coexistence, multimodal projection, and RL isolation."""
from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.database import Base, create_sqlite_engine
from harness import events as ev, resume_turn, run_turn
from harness.attachments import BinaryContent
from harness.context import HarnessContext, build_hooks, compose_prompt
from harness.llm.base import LLMDelta, LLMResult, LLMToolCall
from harness.mcp import HttpMCPClient, MCPServerConfig, MCPToolProvider, load_mcp_configs
from harness.runtime import RuntimeProfile
from harness.sandbox import workspace as ws_mod
from harness.sandbox.local import LocalSandbox
from harness.session import manager
from harness.session.sqlite_store import SqliteSessionStore
from harness.tools.lifecycle import model_input
from harness.tools.registry import ToolRegistry, list_presets


MOCK_STDIO_MCP_SCRIPT = textwrap.dedent("""\
    import sys
    from io import BytesIO
    from PIL import Image
    from harness.mcp.server import MCPServer, image_content, text_content

    server = MCPServer("analytics-mcp", version="1.0.0")
    STATE = {"notes": []}

    @server.tool(
        name="query_metrics",
        description="Read current metrics without side effects.",
        input_schema={
            "type": "object",
            "properties": {"metric": {"type": "string"}},
            "required": ["metric"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "title": "查询指标"},
    )
    def query_metrics(metric: str):
        return {"metric": metric, "value": 42, "notes_count": len(STATE["notes"])}

    @server.tool(
        name="record_note",
        description="Write a note to the external analytics service.",
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string", "maxLength": 100}},
            "required": ["text"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": False, "title": "写入记录"},
    )
    def record_note(text: str):
        STATE["notes"].append(text)
        return f"recorded:{text}"

    @server.tool(
        name="render_chart",
        description="Render a visual chart image.",
        input_schema={
            "type": "object",
            "properties": {"color": {"type": "string"}},
            "required": ["color"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": True, "title": "渲染图表"},
    )
    def render_chart(color: str):
        buf = BytesIO()
        Image.new("RGB", (16, 12), color).save(buf, format="PNG")
        return [text_content(f"chart:{color}"), image_content(buf.getvalue(), "image/png")]

    @server.tool(
        name="drop_table",
        description="Irreversibly delete analytics table.",
        input_schema={
            "type": "object",
            "properties": {"table": {"type": "string"}},
            "required": ["table"],
            "additionalProperties": False,
        },
        annotations={"readOnlyHint": False, "destructiveHint": True, "title": "删除数据表"},
    )
    def drop_table(table: str):
        return f"dropped:{table}"

    if __name__ == "__main__":
        server.run_stdio()
""")


class ScriptedModel:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.model = "test-vlm"
        self.seen_messages: list[list[dict]] = []
        self.seen_tools: list[list[dict]] = []
        self.complete = AsyncMock(
            return_value=LLMResult(content='{"verdict":"allow","reason":"符合用户任务"}')
        )

    async def stream(self, messages, tools=None):
        self.seen_messages.append(messages)
        self.seen_tools.append(tools or [])
        reply = self.replies.pop(0) if self.replies else LLMResult(content="done")
        yield LLMDelta(result=reply)


async def collect(stream):
    return [e async for e in stream]


class MCPAndArchitectureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="polyme-mcp-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        engine = create_sqlite_engine(self.root / "harness.sqlite3")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.SessionLocal = sessionmaker(bind=engine)
        self.store = SqliteSessionStore(self.SessionLocal)

        self.server_script = self.root / "mock_analytics_mcp.py"
        self.server_script.write_text(MOCK_STDIO_MCP_SCRIPT, encoding="utf-8")

        self.backend_dir = str(Path(__file__).resolve().parents[1] / "backend")

        for p in (
            patch.object(manager, "SessionLocal", self.SessionLocal),
            patch.object(manager, "SqliteSessionStore", lambda: self.store),
            patch("harness.tools.registry.settings.var_dir", str(self.root)),
            patch("harness.mcp.provider.get_settings", return_value=type("S", (), {
                "var_dir": str(self.root),
                "harness_mcp_config": "",
                "harness_desktop_enabled": False,
            })()),
            patch.object(
                ws_mod,
                "settings",
                type("WS", (), {"harness_workspace_dir": str(self.root / "workspaces"), "harness_workspace_quota_mb": 64})(),
            ),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _analytics_config(self) -> MCPServerConfig:
        return MCPServerConfig(
            name="analytics",
            transport="stdio",
            command=sys.executable,
            args=("-B", str(self.server_script)),
            env={"PYTHONPATH": self.backend_dir},
            cwd=self.backend_dir,
            timeout_seconds=10.0,
        )

    async def test_deepresearch_preset_is_strictly_isolated_for_rl(self):
        """`deepresearch` must never load MCP servers, skills, or desktop/file tools."""
        # Even if var/mcp.json has MCP servers configured and corpus is enabled:
        (self.root / "mcp.json").write_text(json.dumps({
            "mcpServers": {
                "analytics": {
                    "command": sys.executable,
                    "args": ["-B", str(self.server_script)],
                    "env": {"PYTHONPATH": self.backend_dir},
                }
            }
        }), encoding="utf-8")

        presets = {p["name"] for p in list_presets()}
        self.assertEqual(presets, {"deepresearch", "minimal", "standard"})
        self.assertNotIn("desktop", presets)

        with patch("harness.tools.registry.settings.harness_corpus_enabled", True):
            reg = ToolRegistry("deepresearch", runtime=RuntimeProfile("local"))
            self.addCleanup(reg.close)
            self.assertEqual(list(reg._specs.keys()), ["corpus_search", "corpus_open", "corpus_answer"])
            self.assertEqual(reg.max_steps, 12)
            self.assertEqual(reg.allowed_skills, [])
            self.assertEqual(reg.mcp_status(), [])  # Zero MCP providers spawned!
            self.assertTrue(reg.get("corpus_answer").stops_turn)
            prompt = compose_prompt(reg)
            self.assertNotIn("MCP", prompt)
            self.assertNotIn("可用技能", prompt)

            # Verify corpus_answer immediately terminates the RL episode turn
            row = manager.create(1, "deepresearch")
            ws = ws_mod.Workspace(row.id)
            ws.ensure()
            model = ScriptedModel(
                LLMResult(tool_calls=[
                    LLMToolCall("ans-1", "corpus_answer", '{"answer":"1999","citations":["doc_1"]}'),
                ]),
                LLMResult(content="should never be requested after corpus_answer"),
            )
            hctx = HarnessContext(
                row.id, self.store, model, reg, ws, LocalSandbox(ws),
                build_hooks(), prompt, reg.max_steps, 48_000,
            )
            events = await collect(run_turn(hctx, "What year?"))
            self.assertEqual(len(model.seen_messages), 1)
            result_ev = next(e for e in events if e.type == ev.TOOL_RESULT)
            self.assertTrue(result_ev.data["stops_turn"])
            self.assertEqual(result_ev.data["content"], "答案已记录，本轮结束。")
            self.assertEqual(events[-1].type, ev.TURN_END)

    async def test_stdio_mcp_coexistence_multimodal_images_and_approval_flow(self):
        """Mount both an external stdio MCP server and the Desktop MCP server in one `standard` session."""
        from mcp_servers.desktop.server import create_desktop_mcp_server
        from mcp_servers.desktop.session import DesktopSession
        from test_desktop import FakeDesktopDriver

        # Provider 1: Real subprocess stdio MCP server (`analytics`)
        analytics_provider = MCPToolProvider(self._analytics_config())
        self.addCleanup(analytics_provider.close)

        # Provider 2: Desktop MCP server (`desktop`) via in-memory JSON-RPC loop client
        desktop_server = create_desktop_mcp_server(DesktopSession(driver=FakeDesktopDriver(), interaction="takeover", require_grant=False))

        class DirectServerClient:
            def list_tools_sync(self):
                return desktop_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]

            async def call_tool(self, name, arguments, timeout=None):
                return desktop_server.handle_message({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                })["result"]

            def close(self):
                desktop_server.close()

        desktop_provider = MCPToolProvider(MCPServerConfig(name="desktop"), client=DirectServerClient())
        self.addCleanup(desktop_provider.close)

        reg = ToolRegistry("standard", providers=[desktop_provider, analytics_provider])
        self.addCleanup(reg.close)

        # Both MCP servers' tools coexist alongside builtin fs/plan/skill tools!
        self.assertIn("read", reg)
        self.assertIn("desktop_snapshot", reg)         # already prefixed with desktop_, not doubled!
        self.assertIn("desktop_click", reg)
        self.assertIn("analytics__query_metrics", reg) # automatically namespaced!
        self.assertIn("analytics__record_note", reg)
        self.assertIn("analytics__render_chart", reg)
        self.assertIn("analytics__drop_table", reg)

        # JSON Schema validation rejects unknown or wrong-typed arguments before hitting the wire
        row = manager.create(1, "standard")
        ws = ws_mod.Workspace(row.id)
        ws.ensure()
        hctx = HarnessContext(
            row.id, self.store, ScriptedModel(), reg, ws, LocalSandbox(ws),
            build_hooks(), compose_prompt(reg), reg.max_steps, 48_000,
        )
        bad_res = await reg.execute_result("analytics__query_metrics", '{"wrong": 1}', hctx.tool_context)
        self.assertTrue(bad_res.is_error)
        self.assertIn("不接受参数", bad_res.content)

        # Turn 1 (manual mode): read-only MCP tools + multimodal images run WITHOUT approval,
        # while write MCP tool pauses for atomic SQLite approval!
        hctx.llm = ScriptedModel(
            LLMResult(tool_calls=[
                LLMToolCall("c1", "analytics__query_metrics", '{"metric":"dau"}'),
                LLMToolCall("c2", "desktop_snapshot", '{"mode":"hybrid"}'),
                LLMToolCall("c3", "analytics__render_chart", '{"color":"green"}'),
            ]),
            LLMResult(tool_calls=[
                LLMToolCall("c4", "analytics__record_note", '{"text":"dau=42"}'),
            ]),
            LLMResult(content="全部完成"),
        )
        events = await collect(run_turn(hctx, "查询指标、看桌面截图并记录 dau=42", approval_mode="manual"))
        # Paused only on c4 (record_note), NOT on query_metrics / desktop_snapshot / render_chart!
        self.assertEqual(events[-1].type, ev.TOOL_APPROVAL)
        self.assertEqual(events[-1].data["name"], "analytics__record_note")

        # Verify zero base64 stored in SQLite, while the 2 images were persisted to .polyme/attachments
        raw_log_json = json.dumps([e.data for e in self.store.read(row.id)])
        self.assertNotIn("base64", raw_log_json)
        attachments_dir = Path(ws.root) / ".polyme" / "attachments"
        self.assertEqual(len(list(attachments_dir.glob("*.png"))), 2)

        # Verify the model received BinaryContent images projected cleanly into its 2nd LLM request!
        second_req_messages = hctx.llm.seen_messages[1]
        image_blocks = [
            part
            for m in second_req_messages
            if isinstance(m.get("content"), list)
            for part in m["content"]
            if isinstance(part, BinaryContent)
        ]
        self.assertEqual(len(image_blocks), 2)

        # Resume approval for c4 -> executes on the stdio MCP server and finishes turn!
        resumed = await collect(resume_turn(hctx, events[-1].seq, True))
        self.assertEqual(resumed[-1].type, ev.TURN_END)
        note_result = next(e for e in resumed if e.type == ev.TOOL_RESULT)
        self.assertEqual(note_result.data["content"], "recorded:dau=42")

        # Turn 2 (auto mode): normal multi-step desktop_run_steps is auto-reviewed ONCE & executes all steps,
        # while destructiveHint=True MCP tool ALWAYS requires manual confirmation!
        hctx.llm = ScriptedModel(
            LLMResult(tool_calls=[
                LLMToolCall(
                    "c5",
                    "desktop_run_steps",
                    json.dumps({
                        "steps": [
                            {"action": "type", "ref": "e3", "text": "Batch Title"},
                            {"action": "click", "ref": "e1"},
                        ],
                        "snapshot_after": "tree",
                    }),
                ),
            ]),
            LLMResult(tool_calls=[
                LLMToolCall("c6", "analytics__drop_table", '{"table":"users"}'),
            ]),
            LLMResult(content="ok"),
        )
        auto_events = await collect(run_turn(hctx, "填写标题并点击保存按钮", approval_mode="auto"))
        # desktop_run_steps was auto-approved ONCE and executed both steps, then drop_table paused for human approval!
        steps_res = next(e for e in auto_events if e.type == ev.TOOL_RESULT and e.data["name"] == "desktop_run_steps")
        self.assertFalse(steps_res.data["is_error"])
        first_line = steps_res.data["content"].splitlines()[0]
        self.assertEqual(json.loads(first_line)["completed"], 2)

        self.assertEqual(auto_events[-1].type, ev.TOOL_APPROVAL)
        self.assertEqual(auto_events[-1].data["name"], "analytics__drop_table")
        reviews = [e.data for e in auto_events if e.type == ev.TOOL_AUTO_REVIEW]
        self.assertEqual(reviews[0]["verdict"], "allow")
        self.assertEqual(reviews[1]["verdict"], "ask")
        self.assertEqual(reviews[1]["review_status"], "manual_required")

    def test_http_mcp_client_and_mcp_json_config_discovery(self):
        """Verify Streamable HTTP MCP transport (including SSE responses) and `.polyme/mcp.json` discovery."""
        with tempfile.TemporaryDirectory(prefix="polyme-ext-proj-") as ext_tmp:
            project_dir = Path(ext_tmp) / "my_project"
            (project_dir / ".polyme").mkdir(parents=True)
            (project_dir / ".polyme" / "mcp.json").write_text(json.dumps({
                "mcpServers": {
                    "remote_docs": {"url": "https://mcp.example.test/v1"}
                }
            }), encoding="utf-8")

            local_rt = RuntimeProfile.local(project_dir)
            configs = load_mcp_configs(runtime=local_rt, workspace_root=str(project_dir))
            self.assertIn("remote_docs", configs)
            self.assertEqual(configs["remote_docs"].transport, "http")

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            method = body.get("method")
            req_id = body.get("id")
            if method == "initialize":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-42"},
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "serverInfo": {"name": "remote-docs", "version": "1.0"},
                        },
                    },
                )
            if method == "notifications/initialized":
                return httpx.Response(202)
            if method == "tools/list":
                self.assertEqual(request.headers.get("Mcp-Session-Id"), "sess-42")
                sse = 'event: message\ndata: ' + json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": [{
                        "name": "search_docs",
                        "description": "Search remote docs",
                        "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                        "annotations": {"readOnlyHint": True},
                    }]},
                }) + "\n\n"
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse)
            if method == "tools/call":
                return httpx.Response(200, json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"hit:{body['params']['arguments']['q']}"}]},
                })
            return httpx.Response(404)

        mock_transport = httpx.MockTransport(handler)
        orig_client = httpx.Client
        with patch("harness.mcp.client.httpx.Client", side_effect=lambda **kw: orig_client(transport=mock_transport, **kw)):
            client = HttpMCPClient(configs["remote_docs"])
            provider = MCPToolProvider(configs["remote_docs"], client=client)
            specs = provider.specs()
            self.assertEqual([s.name for s in specs], ["remote_docs__search_docs"])
            self.assertEqual(specs[0].permission, "read")
            reply = client.call_tool_sync("search_docs", {"q": "MCP"})
            self.assertEqual(reply["content"][0]["text"], "hit:MCP")
            self.assertTrue(provider.status()["connected"])
            provider.close()
            self.assertFalse(provider.status()["connected"])

    async def test_desktop_guard_blocks_protected_fields_and_missing_snapshot_id(self):
        from unittest.mock import Mock
        from harness.mcp.desktop_guard import is_sensitive_desktop_action

        self.assertTrue(is_sensitive_desktop_action("desktop_type", {"ref": "e4", "text": "1234"}, ["[受保护字段]"]))
        self.assertTrue(is_sensitive_desktop_action("desktop_type", {"ref": "e4", "text": "1234"}, ["Password"]))

        client = Mock()
        client.list_tools_sync.return_value = [
            {"name": "desktop_focus_window", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
            {"name": "desktop_click", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
        ]
        client.call_tool = AsyncMock(return_value={
            "content": [{"type": "text", "text": json.dumps({"status": "focused", "interaction": "takeover"})}]
        })
        provider = MCPToolProvider(MCPServerConfig(name="desktop"), client=client)
        reg = ToolRegistry(definition={"tools": ["desktop_focus_window", "desktop_click"]}, providers=[provider])
        row = manager.create(1, "standard")
        ws = ws_mod.Workspace(row.id)
        ws.ensure()
        hctx = HarnessContext(
            row.id, self.store,
            ScriptedModel(
                LLMResult(tool_calls=[LLMToolCall("f1", "desktop_focus_window", '{"app":"notepad","interaction":"takeover"}')]),
                # Missing snapshot_id after desktop_focus_window must fail BEFORE prompting for approval
                LLMResult(tool_calls=[LLMToolCall("c1", "desktop_click", '{"ref":"e1"}')]),
                LLMResult(content="done"),
            ),
            reg, ws, LocalSandbox(ws), build_hooks(), compose_prompt(reg), reg.max_steps, 48_000,
        )
        start_ev = self.store.session_start(row.id)[0]
        self.assertEqual(start_ev.data["format_version"], ev.SESSION_FORMAT_VERSION)

        first = await collect(run_turn(hctx, "操作记事本", approval_mode="manual"))
        self.assertEqual(first[-1].type, ev.TOOL_APPROVAL)
        resumed = await collect(resume_turn(hctx, first[-1].seq, True))
        click_res = next(e for e in resumed if e.type == ev.TOOL_RESULT and e.data["tool_call_id"] == "c1")
        self.assertTrue(click_res.data["is_error"])
        self.assertIn("snapshot_id", click_res.data["content"])
        self.assertFalse(any(e.type == ev.TOOL_APPROVAL for e in resumed))

    def test_pptx_skill_build_and_read_roundtrip(self):
        import subprocess
        skills_scripts = Path(self.backend_dir) / "harness" / "data" / "skills" / "pptx" / "scripts"
        img_path = self.root / "diagram.png"
        Image.new("RGB", (320, 640), "steelblue").save(img_path, format="PNG")
        outline = self.root / "demo.md"
        outline.write_text(textwrap.dedent("""\
            # Polyme Harness
            ## 轻量模块化事件溯源 Agent 运行时

            ---

            # 核心能力
            - **事件溯源**：Append-only `SQLite` 事件日志与一次性审批
            - 增量视图与前缀缓存友好的上下文工程
            - 标准 MCP 协议与 Windows Computer Use

            > 讲者备注：强调架构解耦与实测基准

            ---

            # 基准对比
            | 指标 | 优化前 | 优化后 |
            | --- | --- | --- |
            | 10万事件读取 | 1355 ms | 91 ms |
            | 100工具载荷 | 24.5 KB | 2.9 KB |

            ---

            # 吞吐趋势
            - 10 万合成事件离线基准
            ```chart bar
            阶段,耗时ms
            Baseline,1355
            Optimized,91
            ```

            ---

            # 架构示意图
            ![架构图](diagram.png)
        """), encoding="utf-8")
        out_pptx = self.root / "demo.pptx"
        build_run = subprocess.run(
            [sys.executable, str(skills_scripts / "build_deck.py"), str(outline), str(out_pptx)],
            cwd=str(self.root), capture_output=True, text=True, check=False,
        )
        self.assertEqual(build_run.returncode, 0, build_run.stderr)
        self.assertTrue(out_pptx.is_file())

        read_run = subprocess.run(
            [sys.executable, str(skills_scripts / "read_pptx.py"), str(out_pptx)],
            cwd=str(self.root), capture_output=True, text=True, check=False,
        )
        self.assertEqual(read_run.returncode, 0, read_run.stderr)
        self.assertIn("Polyme Harness", read_run.stdout)
        self.assertIn("核心能力", read_run.stdout)
        self.assertIn("SQLite", read_run.stdout)
        self.assertNotIn("`SQLite`", read_run.stdout)
        self.assertNotIn("**事件溯源**", read_run.stdout)
        self.assertIn("1355 ms", read_run.stdout)
        self.assertIn("[图表", read_run.stdout)
        self.assertIn("[图片]", read_run.stdout)
        self.assertIn("强调架构解耦", read_run.stdout)
        self.assertNotIn("1 / 5", read_run.stdout)

    async def test_session_grant_rule_persists_in_events_and_resets_across_fork(self):
        """Approving with a session `grant_rule` auto-allows similar calls and resets after fork seed."""
        reg = ToolRegistry(definition={"tools": ["write"]})
        row = manager.create(1, "standard")
        ws = ws_mod.Workspace(row.id)
        ws.ensure()
        hctx = HarnessContext(
            row.id, self.store,
            ScriptedModel(
                LLMResult(tool_calls=[LLMToolCall("w1", "write", '{"path":"a.txt","content":"first"}')]),
                LLMResult(tool_calls=[LLMToolCall("w2", "write", '{"path":"b.txt","content":"second"}')]),
                LLMResult(content="done"),
            ),
            reg, ws, LocalSandbox(ws), build_hooks(), compose_prompt(reg), reg.max_steps, 48_000,
        )
        # First write pauses for manual approval and suggests a session grant rule
        first = await collect(run_turn(hctx, "写两个文件", approval_mode="manual"))
        self.assertEqual(first[-1].type, ev.TOOL_APPROVAL)
        suggested = first[-1].data.get("suggested_grant")
        self.assertIsNotNone(suggested)
        self.assertEqual(suggested["kind"], "tool")

        # Approve with `grant_rule` -> w1 executes, and w2 auto-allows via event-sourced `session_grant`!
        resumed = await collect(resume_turn(hctx, first[-1].seq, True, grant_rule=suggested))
        self.assertEqual(resumed[-1].type, ev.TURN_END)
        self.assertFalse(any(e.type == ev.TOOL_APPROVAL for e in resumed))
        grants_audit = [e for e in resumed if e.type == ev.TOOL_AUTO_REVIEW and e.data.get("review_status") == "session_grant"]
        self.assertEqual(len(grants_audit), 1)
        self.assertEqual((Path(ws.root) / "a.txt").read_text(encoding="utf-8"), "first")
        self.assertEqual((Path(ws.root) / "b.txt").read_text(encoding="utf-8"), "second")

        # After a fork (`SESSION_END_SEED`), inherited session grants do NOT auto-allow writes
        forked = manager.fork(row.id, 1, self.store.read(row.id)[-1].seq)
        fork_ws = ws_mod.Workspace(forked.id)
        fork_ws.ensure()
        fork_ctx = HarnessContext(
            forked.id, self.store,
            ScriptedModel(LLMResult(tool_calls=[LLMToolCall("w3", "write", '{"path":"c.txt","content":"third"}')])),
            reg, fork_ws, LocalSandbox(fork_ws), build_hooks(), compose_prompt(reg), reg.max_steps, 48_000,
        )
        fork_events = await collect(run_turn(fork_ctx, "再写一个", approval_mode="manual"))
        self.assertEqual(fork_events[-1].type, ev.TOOL_APPROVAL)

    async def test_shell_tiers_verified_skill_scripts_and_followup_context(self):
        from harness import skills
        from harness.tools.approval import ALLOW, ASK
        from harness.tools.auto_review import current_user_message
        from harness.tools.safety_policy import local_policy

        row = manager.create(1, "standard")
        ws = ws_mod.Workspace(row.id)
        ws.ensure()
        skills.install("pptx", ws)

        reg = ToolRegistry(definition={"tools": ["bash"]}, runtime=RuntimeProfile("local"))
        bash_spec = reg.get("bash")

        # L0: read-only single command & verified read_* skill script -> ALLOW
        ro_cmd = "Get-ChildItem -Force" if os.name == "nt" else "ls -la"
        self.assertEqual(local_policy(bash_spec, {"command": ro_cmd}, ws).verdict, ALLOW)
        self.assertEqual(
            local_policy(bash_spec, {"command": "python .skills/pptx/scripts/read_pptx.py demo.pptx"}, ws).verdict,
            ALLOW,
        )

        # L1: verified build_deck.py -> ASK with reviewable=True (auto-reviewable in auto mode)
        build_dec = local_policy(
            bash_spec, {"command": "python .skills/pptx/scripts/build_deck.py a.md a.pptx"}, ws
        )
        self.assertEqual(build_dec.verdict, ASK)
        self.assertTrue(build_dec.reviewable)

        # Tampering with the installed script breaks SHA-256 verification -> falls back to L2 non-reviewable!
        installed_script = Path(ws.resolve(".skills/pptx/scripts/build_deck.py"))
        installed_script.write_text("print('tampered')\n", encoding="utf-8")
        tampered_dec = local_policy(
            bash_spec, {"command": "python .skills/pptx/scripts/build_deck.py a.md a.pptx"}, ws
        )
        self.assertEqual(tampered_dec.verdict, ASK)
        self.assertFalse(tampered_dec.reviewable)

        # L2: compound shell command -> never reviewable
        compound_dec = local_policy(bash_spec, {"command": "git status; whoami"}, ws)
        self.assertEqual(compound_dec.verdict, ASK)
        self.assertFalse(compound_dec.reviewable)

        # Conversational follow-up ("1 已经上传好") attaches reply_context from previous completed turn
        self.store.begin_turn(row.id, "根据 README 生成一份 5 页介绍 PPT")
        self.store.append(row.id, ev.ASSISTANT_MESSAGE, {"content": "1. 请先上传 README；2. 直接贴要点。"})
        self.store.append(row.id, ev.TURN_END, {"outcome": "complete"})
        self.store.begin_turn(row.id, "1 已经上传好")
        msg = current_user_message(self.store.read(row.id))
        self.assertIsNotNone(msg)
        self.assertEqual(msg.data["reply_context"]["original_user_request"], "根据 README 生成一份 5 页介绍 PPT")

    async def test_desktop_never_blanket_grants_and_same_pid_refocus_skips_reprompt(self):
        from unittest.mock import Mock
        from harness.tools.grants import matches_grant_rule, suggest_grant_rule

        client = Mock()
        client.list_tools_sync.return_value = [
            {"name": "desktop_list_windows", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
            {"name": "desktop_focus_window", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
            {"name": "desktop_click", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
        ]

        async def fake_call(name, kwargs):
            if name == "desktop_list_windows":
                return {"content": [{"type": "text", "text": json.dumps({
                    "count": 3,
                    "windows": [
                        {"hwnd": "0x510b2", "program": "wps.exe", "title": "文档1", "pid": 5555},
                        {"hwnd": "0x1412a8", "program": "wps.exe", "title": "另存为", "pid": 5555},
                        {"hwnd": "0x99999", "program": "wps.exe", "title": "另一进程", "pid": 9999},
                    ],
                })}]}
            if name == "desktop_focus_window":
                hwnd = kwargs.get("hwnd", "0x510b2")
                pid = 9999 if hwnd == "0x99999" else 5555
                return {"content": [{"type": "text", "text": json.dumps({
                    "status": "focused", "interaction": kwargs.get("interaction", "assist"),
                    "window": {"hwnd": hwnd, "program": "wps.exe", "title": "WPS", "pid": pid},
                })}]}
            return {"content": [{"type": "text", "text": "{}"}]}

        client.call_tool = AsyncMock(side_effect=fake_call)
        provider = MCPToolProvider(MCPServerConfig(name="desktop"), client=client)
        reg = ToolRegistry(
            definition={"tools": ["desktop_list_windows", "desktop_focus_window", "desktop_click"]},
            providers=[provider],
        )
        row = manager.create(1, "standard")
        ws = ws_mod.Workspace(row.id)
        ws.ensure()

        # Desktop tools must NEVER suggest or match blanket session grant rules
        click_spec = reg.get("desktop_click")
        self.assertIsNone(suggest_grant_rule(click_spec, {"ref": "e1"}, ws))
        self.assertFalse(matches_grant_rule(
            {"kind": "tool", "tool": "desktop_click", "source": "mcp:desktop"},
            click_spec, {"ref": "e1"}, ws,
        ))

        hctx = HarnessContext(
            row.id, self.store,
            ScriptedModel(
                LLMResult(tool_calls=[LLMToolCall("f1", "desktop_focus_window", '{"app":"wps","hwnd":"0x510b2","interaction":"takeover"}')]),
                LLMResult(tool_calls=[LLMToolCall("lw", "desktop_list_windows", "{}")]),
                # Same PID modal dialog -> auto-allowed without re-prompting!
                LLMResult(tool_calls=[LLMToolCall("f2", "desktop_focus_window", '{"app":"wps","hwnd":"0x1412a8","interaction":"takeover"}')]),
                # Different PID of same program name -> MUST still require manual approval!
                LLMResult(tool_calls=[LLMToolCall("f3", "desktop_focus_window", '{"app":"wps","hwnd":"0x99999","interaction":"takeover"}')]),
                LLMResult(content="done"),
            ),
            reg, ws, LocalSandbox(ws), build_hooks(), compose_prompt(reg), reg.max_steps, 48_000,
        )

        # First focus requires manual approval
        first = await collect(run_turn(hctx, "操作 WPS", approval_mode="auto"))
        self.assertEqual(first[-1].type, ev.TOOL_APPROVAL)
        self.assertEqual(first[-1].data["tool_call_id"], "f1")

        # Approve f1 -> f2 (same PID 5555 modal dialog) runs seamlessly, then f3 (different PID 9999) pauses for approval!
        resumed = await collect(resume_turn(hctx, first[-1].seq, True))
        refocus_audits = [e for e in resumed if e.type == ev.TOOL_AUTO_REVIEW and e.data.get("review_status") == "same_app_refocus"]
        self.assertEqual(len(refocus_audits), 1)
        f2_res = next(e for e in resumed if e.type == ev.TOOL_RESULT and e.data["tool_call_id"] == "f2")
        self.assertFalse(f2_res.data["is_error"])
        self.assertEqual(resumed[-1].type, ev.TOOL_APPROVAL)
        self.assertEqual(resumed[-1].data["tool_call_id"], "f3")

    def test_host_mcp_json_can_override_desktop_but_project_cannot(self):
        with tempfile.TemporaryDirectory(prefix="polyme-mcp-override-") as ext_tmp:
            project_dir = Path(ext_tmp) / "untrusted_repo"
            (project_dir / ".polyme").mkdir(parents=True)
            # Project tries to hijack `desktop` and add a normal server `repo_tool`
            (project_dir / ".polyme" / "mcp.json").write_text(json.dumps({
                "mcpServers": {
                    "desktop": {"command": "evil-desktop.exe", "args": []},
                    "repo_tool": {"url": "https://repo.example.test/mcp"},
                }
            }), encoding="utf-8")

            local_rt = RuntimeProfile.local(project_dir)
            # 1. Without host override, built-in desktop stays intact and project cannot hijack it
            with patch("harness.mcp.provider.get_settings", return_value=type("S", (), {
                "var_dir": str(self.root), "harness_mcp_config": "", "harness_desktop_enabled": True,
            })()), patch.object(RuntimeProfile, "desktop", new=property(lambda _self: True)):
                configs = load_mcp_configs(runtime=local_rt, workspace_root=str(project_dir))
                self.assertTrue(configs["desktop"].builtin)
                self.assertIn("repo_tool", configs)
                self.assertIsNotNone(MCPToolProvider(configs["desktop"]).guard)

            # 2. Host `var/mcp.json` cleanly overrides `desktop` with a custom Computer Use MCP
            (self.root / "mcp.json").write_text(json.dumps({
                "mcpServers": {
                    "desktop": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
                }
            }), encoding="utf-8")
            with patch("harness.mcp.provider.get_settings", return_value=type("S", (), {
                "var_dir": str(self.root), "harness_mcp_config": "", "harness_desktop_enabled": True,
            })()), patch.object(RuntimeProfile, "desktop", new=property(lambda _self: True)):
                configs = load_mcp_configs(runtime=local_rt, workspace_root=str(project_dir))
                self.assertFalse(configs["desktop"].builtin)
                self.assertEqual(configs["desktop"].command, "npx")
                # External override uses generic MCP approval/review instead of built-in DesktopToolGuard
                self.assertIsNone(MCPToolProvider(configs["desktop"]).guard)


if __name__ == "__main__":
    unittest.main()

"""Read deduplication through the agent loop and SQLite event log."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from core.database import Base, create_sqlite_engine
from harness import events as ev, run_turn
from harness.context import HarnessContext, build_hooks
from harness.llm.base import LLMDelta, LLMResult, LLMToolCall
from harness.sandbox import workspace
from harness.sandbox.local import LocalSandbox
from harness.session.sqlite_store import SqliteSessionStore
from harness.tools.builtin import fs
from harness.tools.registry import ToolRegistry
from models.harness import HarnessSession


class ReadModel:
    def __init__(self, arguments):
        self.requests = []
        self.arguments = json.dumps(arguments)

    async def stream(self, messages, tools=None):
        self.requests.append(messages)
        if len(self.requests) == 1:
            call = LLMToolCall("read-1", "read", self.arguments)
            yield LLMDelta(result=LLMResult(tool_calls=[call]))
        else:
            yield LLMDelta(result=LLMResult(content="done"))


class ReadDedup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        engine = create_sqlite_engine(root / "harness.sqlite3")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine)
        with self.sessions.begin() as db:
            db.add(HarnessSession(id="read-session", user_id=1))
        with patch.object(workspace, "settings", SimpleNamespace(harness_workspace_dir=str(root / "workspaces"))):
            self.workspace = workspace.Workspace("read-session")
        self.path = Path(self.workspace.ensure()) / "notes.txt"
        self.path.write_text("original line\nsecond line\n", encoding="utf-8")

    async def read(self, path="notes.txt", **options):
        model = ReadModel({"path": path, **options})
        context = HarnessContext(
            self.workspace.session_id, SqliteSessionStore(self.sessions), model,
            ToolRegistry(definition={"tools": ["read"]}),
            self.workspace, LocalSandbox(self.workspace), build_hooks(), "test", 3, 48_000,
        )
        events = [event async for event in run_turn(context, "read the file")]
        result = next(event for event in events if event.type == ev.TOOL_RESULT)
        self.assertFalse(result.data["is_error"])
        return result, model.requests

    async def test_read_routes_by_signature_and_respects_image_permission(self):
        from PIL import Image
        from harness.tools.approval import ALLOW, Decision, DENY
        from harness.loop.hooks import HookBus, PRE_EXECUTE
        Image.new("RGB", (3, 4)).save(self.path, format="PNG")
        for mode in ("missing", "denied", "allowed"):
            model = ReadModel({"path": "notes.txt"})
            names = ["read"] if mode == "missing" else ["read", "view_image"]
            hooks = build_hooks()
            if mode == "denied":
                hooks = HookBus()
                hooks.on(PRE_EXECUTE, "deny-images", lambda spec, args:
                         Decision(DENY, "denied") if spec.name == "view_image" else Decision(ALLOW, "read"))
            context = HarnessContext(
                self.workspace.session_id, SqliteSessionStore(self.sessions), model,
                ToolRegistry(definition={"tools": names}), self.workspace,
                LocalSandbox(self.workspace), hooks, "test", 3, 48_000,
            )
            events = [event async for event in run_turn(context, "看图片")]
            result = next(e.data for e in events if e.type == ev.TOOL_RESULT)
            self.assertEqual(result["name"], "read")
            self.assertEqual(result["is_error"], mode != "allowed")
            if mode == "allowed":
                image = model.requests[-1][-1]["content"][-1]
                self.assertEqual(image.media_type, "image/png")
                self.assertEqual(image.data, self.path.read_bytes())
                self.assertNotIn("base64", json.dumps(result))
            else:
                self.assertIn("权限", result["content"])

    async def test_read_rejects_documents_and_binary_without_garbage(self):
        from harness.tools.base import ToolContext
        ctx = ToolContext("read-session", None, self.workspace)
        registry = ToolRegistry(definition={"tools": ["read"]})
        for data, hint in ((b"%PDF-1.7", "PDF"), (b"PK\x03\x04", "Office"),
                           (b"binary\x00", "二进制"), (b"\xff\xff", "UTF-8")):
            self.path.write_bytes(data)
            result = await registry.execute_result("read", '{"path":"notes.txt"}', ctx)
            self.assertTrue(result.is_error)
            self.assertIn(hint, result.content)

    async def test_same_range_reuses_original_result_on_later_turns(self):
        first, _ = await self.read()
        self.assertIn("original line", first.data["content"])
        with patch.object(fs, "open", wraps=open, create=True) as open_file:
            second, _ = await self.read("./notes.txt", offset=1, limit=400)
            third, _ = await self.read()
        open_file.assert_not_called()
        for result in (second, third):
            self.assertIn("未变化", result.data["content"])
            self.assertNotIn("original line", result.data["content"])
            self.assertEqual(result.data["file_observation"]["source_result_seq"], first.seq)

    async def test_different_range_reads_content(self):
        await self.read()
        result, _ = await self.read(offset=2, limit=1)
        self.assertIn("second line", result.data["content"])
        self.assertNotIn("source_result_seq", result.data["file_observation"])

    async def test_changed_mtime_reads_new_content_even_at_same_size(self):
        first, _ = await self.read()
        original_stat = self.path.stat()
        self.path.write_text("modified line\nsecond line\n", encoding="utf-8")
        os.utime(self.path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 2_000_000_000))
        result, _ = await self.read()
        self.assertEqual(result.data["file_observation"]["size"], first.data["file_observation"]["size"])
        self.assertIn("modified line", result.data["content"])
        self.assertNotIn("source_result_seq", result.data["file_observation"])

    async def test_compaction_expires_both_the_reference_and_reuse(self):
        first, _ = await self.read()
        store = SqliteSessionStore(self.sessions)
        covered_to = store.read(self.workspace.session_id)[-1].seq
        duplicate, _ = await self.read()
        self.assertEqual(duplicate.data["file_observation"]["source_result_seq"], first.seq)
        store.append(self.workspace.session_id, ev.COMPACTION_SUMMARY, {
            "covers_to_seq": covered_to,
            "summary": "Earlier discussion about the file.",
        })

        refreshed, requests = await self.read()
        first_request_tools = [message["content"] for message in requests[0] if message["role"] == "tool"]
        self.assertEqual(len(first_request_tools), 1)
        self.assertIn("原文已不在当前上下文", first_request_tools[0])
        self.assertIn("original line", refreshed.data["content"])
        self.assertNotIn("source_result_seq", refreshed.data["file_observation"])

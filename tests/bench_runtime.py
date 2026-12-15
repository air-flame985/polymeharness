"""Offline measurements with a temporary database, fake UIA driver and local schema fixtures."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest.mock import Mock, patch

import test_approvals as offline
from test_desktop import DesktopSession, FakeDesktopDriver, ControlNode
from harness.mcp.protocol import MCPServerConfig
from harness.mcp.provider import MCPToolProvider
from harness.tools.registry import ToolRegistry


def size(payload):
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def approvals(count=16):
    context = offline.Approvals().context()
    store = context.store
    session_id = context.session_id
    store.begin_turn(session_id, "fixture")
    marker = store.append(session_id, offline.ev.TOOL_APPROVAL, {"name": "write", "tool_call_id": "once"})
    barrier = Barrier(count)

    def claim(index):
        barrier.wait(timeout=10)
        try:
            store.claim_approval(session_id, marker.seq, True)
            return 1
        except offline.ConflictError:
            return 0

    with ThreadPoolExecutor(max_workers=count) as pool:
        winners = sum(pool.map(claim, range(count)))
    assert winners == 1
    assert sum(event.type == offline.ev.TOOL_APPROVAL_DECISION for event in store.read(session_id)) == 1
    return dict(contenders=count, claimed=winners, rejected=count-winners)


def desktop():
    driver = FakeDesktopDriver()
    driver.nodes = [ControlNode(f"btn-{index}", "", "Button", f"Control {index}",
                                (0, 100, 200, 150), ("click",)) for index in range(100)]
    session = DesktopSession(driver)
    session.focus_window(app="chrome.exe")
    driver.capture = Mock(side_effect=offline.ConflictError("capture timeout"))
    original = driver.semantic_action

    def invoke(hwnd, identity, action):
        index = int(identity.split("-")[1])
        driver.nodes[index] = replace(driver.nodes[index], name=f"Done {index}")
        return original(hwnd, identity, action)

    driver.semantic_action = invoke
    full_bytes = delta_bytes = verified = recovered = 0
    for index in range(20):
        snapshot = json.loads(session.snapshot(mode="hybrid")[0]["text"])
        recovered += int(snapshot["status"] == "partial" and len(snapshot["controls"]) == 100)
        target = next(ref for ref, node in snapshot["controls"].items() if node["name"] == f"Control {index}")
        result = session.checked_action(session.click, snapshot_id=snapshot["snapshot_id"],
                                        ref=target, expect_name=f"Done {index}")
        verified += int(result["delivery"] == "verified" and driver.nodes[index].name == f"Done {index}")
        reconstructed = snapshot["controls"]
        for ref, fields in result["diff"]["changed"].items():
            reconstructed[ref].update(fields)
        assert reconstructed == session.visible
        full_bytes += size({"controls": session.visible})
        delta_bytes += size({"diff": result["diff"]})
    assert len(driver.uia_calls) == verified == recovered == 20
    assert not (driver.mouse_calls or driver.key_calls or driver.text_calls)
    return dict(actions=20, verified=verified, capture_failures=driver.capture.call_count,
                tree_recoveries=recovered, uia=len(driver.uia_calls), mouse=len(driver.mouse_calls),
                nodes=100, full_controls_bytes=full_bytes, diff_bytes=delta_bytes)


async def discovery():
    configs = {f"service{index}": MCPServerConfig(name=f"service{index}") for index in range(10)}
    schemas = [{"name": f"query_{index}", "description": "Look up a record by its external identifier.",
                "inputSchema": {"type": "object", "properties": {"record": {"type": "string"}},
                                "required": ["record"], "additionalProperties": False},
                "annotations": {"readOnlyHint": True}} for index in range(10)]
    client = Mock()
    client.list_tools_sync.return_value = schemas
    preset = {"tools": ["mcp:*"]}
    with patch("harness.tools.registry.settings.harness_mcp_enabled", True), patch(
        "harness.mcp.provider.build_mcp_client", return_value=client
    ):
        lazy = ToolRegistry(definition=preset, mcp_configs=configs)
        cold = size(lazy.schemas())
        assert client.list_tools_sync.call_count == 0
        result = await lazy.execute_result("mcp_discover", '{"server":"service0"}', None)
        assert not result.is_error and client.list_tools_sync.call_count == 1
        active = size(lazy.schemas())
        providers = [MCPToolProvider(config, client=client) for config in configs.values()]
        eager = ToolRegistry(definition=preset, providers=providers)
        assert len(eager.schemas()) == 100 and len(lazy.schemas()) == 11
        return dict(servers=10, tools=100, eager_bytes=size(eager.schemas()),
                    catalog_bytes=cold, one_loaded_bytes=active, active_schemas=len(lazy.schemas()))


if __name__ == "__main__":
    offline.Approvals.setUpClass()
    try:
        print(json.dumps(dict(runtime=approvals(), desktop=desktop(), mcp=asyncio.run(discovery()))))
    finally:
        offline.tearDownModule()

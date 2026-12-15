"""Whether a tool call may proceed, and who decides.

The policy is the guard in front of every execution. It is the reason a public
deployment can hand an agent a shell or external MCP servers safely: anything
not provably read-only or harmless stops and waits for a person (or isolated
auto-review).
"""
import json
import logging
from functools import lru_cache
from pathlib import Path

from core.config import get_settings
from harness.sandbox.local import parse_command
from harness.tools.base import PERMISSION_EXEC, PERMISSION_WRITE, ToolSpec

logger = logging.getLogger(__name__)

ALLOWLIST_FILE = Path(__file__).resolve().parent.parent / "data" / "shell_allowlist.json"

ALLOW = "allow"
ASK = "ask"
DENY = "deny"


class Decision:
    def __init__(self, verdict: str, reason: str = "", *, reviewable: bool = False):
        self.verdict = verdict
        self.reason = reason
        self.reviewable = reviewable

    @property
    def allowed(self) -> bool:
        return self.verdict == ALLOW


@lru_cache()
def _allowlist() -> tuple[frozenset, frozenset]:
    try:
        with open(ALLOWLIST_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return frozenset(raw.get("auto_approved", [])), frozenset(raw.get("denied", []))
    except (OSError, json.JSONDecodeError) as e:
        # An unreadable allowlist must fail closed: every command asks.
        logger.error("[harness] shell allowlist unreadable (%s); all commands will ask", e)
        return frozenset(), frozenset()


class ApprovalPolicy:
    """Default policy: reads are free, writes/external actions are judged, exec is allowlist-checked."""

    def __init__(self, native=False):
        self.native = native

    def decide(self, spec: ToolSpec, args: dict) -> Decision:
        if self.native and spec.module == "shell":
            from harness.tools.safety_policy import local_policy
            return local_policy(spec, args, None)
        if spec.annotations.destructive:
            return Decision(ASK, f"工具 {spec.name} 标记为破坏性或高风险操作，需要人工批准")
        if spec.permission == PERMISSION_EXEC:
            return self._judge_command(str(args.get("command", "")))
        if spec.permission == PERMISSION_WRITE:
            if spec.source != "builtin":
                return Decision(ASK, f"外部工具 {spec.name}（{spec.source}）执行交互或修改操作，需要批准")
            if get_settings().harness_write_approval:
                return Decision(ASK, "写入工作区需要人工批准")
            return Decision(ALLOW)
        return Decision(ALLOW)

    @staticmethod
    def _judge_command(command: str) -> Decision:
        allowed, denied = _allowlist()
        try:
            argv = parse_command(command)
        except Exception as e:
            return Decision(ASK, f"命令无法解析（{e}），需要人工确认")

        program = Path(argv[0]).name
        if program in denied:
            return Decision(DENY, f"命令 {program} 在禁用清单中，不允许执行")
        if program in allowed:
            return Decision(ALLOW)
        return Decision(ASK, f"命令 {program} 不在自动放行白名单中，需要人工批准")


class StrictApprovalPolicy(ApprovalPolicy):
    """The policy inside a subagent, where `ask` has no one to ask."""

    def decide(self, spec: ToolSpec, args: dict) -> Decision:
        decision = super().decide(spec, args)
        if decision.verdict == ASK:
            return Decision(DENY, f"{decision.reason}——但子代理无法请求人工批准，请改用别的办法")
        return decision

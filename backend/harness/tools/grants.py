"""Event-sourced session-scoped approval grant rules.

Rules are never stored only in RAM: when a user selects "Approve & allow similar
for this session", the narrow rule dict is persisted inside the
`tool/approval_decision` event. Active grants are purely derived from the log
after the latest `session/end-seed`, so `/resume` restores them and `/fork`
starts with a clean boundary.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from core.paths import BACKEND_DIR
from harness import events as ev
from harness.events import SessionEvent
from harness.skills.registry import INSTALL_DIR
from harness.tools.base import ToolSpec
from harness.tools.safety_policy import (
    _is_safe_workspace_arg,
    inspect_verified_skill_script,
    split_simple_command,
)


def suggest_grant_rule(spec: ToolSpec, args: dict[str, Any], workspace) -> dict[str, Any] | None:
    """Build a safe, narrow session-scoped grant rule for an approval prompt, or None."""
    if spec.annotations.destructive:
        return None
    # Desktop actions are either focus grants or sensitive escalations (non-sensitive
    # takeover actions already auto-allow locally), so never blanket-grant desktop tools.
    if spec.source == "mcp:desktop":
        return None

    if spec.module == "fs" and spec.name in ("write", "edit"):
        target = args.get("path")
        if workspace and workspace.project and isinstance(target, str):
            try:
                if Path(workspace.resolve(target)).is_relative_to(BACKEND_DIR.resolve()):
                    return None
            except Exception:
                return None
        action_label = "写入" if spec.name == "write" else "修改"
        return {
            "kind": "tool",
            "tool": spec.name,
            "source": spec.source,
            "root": workspace.root if workspace else "",
            "label": f"本会话允许 {spec.name} {action_label}工作区内文件",
        }

    if spec.module == "shell":
        command = str(args.get("command") or "").strip()
        skill_info = inspect_verified_skill_script(command, workspace)
        if skill_info is not None:
            skill_name = skill_info["skill"]
            return {
                "kind": "skill_scripts",
                "skill": skill_name,
                "root": workspace.root if workspace else "",
                "label": f"本会话允许运行已校验的 {skill_name} 技能脚本",
            }
        tokens = split_simple_command(command)
        if not tokens:
            return None
        if not all(_is_safe_workspace_arg(t) for t in tokens[1:]):
            return None
        program = Path(tokens[0]).name.casefold().removesuffix(".exe")
        if not program:
            return None
        return {
            "kind": "shell_program",
            "program": program,
            "root": workspace.root if workspace else "",
            "label": f"本会话允许在当前工作区执行单命令 {program}（无管道/重定向）",
        }

    if spec.source.startswith("mcp:"):
        return {
            "kind": "tool",
            "tool": spec.name,
            "source": spec.source,
            "root": workspace.root if workspace else "",
            "label": f"本会话允许调用 {spec.name}",
        }

    return None


def session_grant_rules(log: list[SessionEvent]) -> list[dict[str, Any]]:
    """Derive active user-granted session rules from persisted approval decisions."""
    seed_seq = -1
    for event in reversed(log):
        if event.type == ev.SESSION_END_SEED:
            seed_seq = event.seq
            break

    rules: list[dict[str, Any]] = []
    for event in log:
        if event.seq <= seed_seq:
            continue
        if event.type == ev.TOOL_APPROVAL_DECISION and event.data.get("approved"):
            rule = event.data.get("grant_rule")
            if isinstance(rule, dict) and rule.get("kind"):
                rules.append(rule)
    return rules


def matches_grant_rule(rule: dict[str, Any], spec: ToolSpec, args: dict[str, Any], workspace) -> bool:
    """Strictly check whether a proposed call falls inside a previously granted rule."""
    if spec.annotations.destructive:
        return False
    if spec.source == "mcp:desktop":
        return False

    expected_root = rule.get("root", "")
    current_root = workspace.root if workspace else ""
    if expected_root and expected_root != current_root:
        return False

    kind = rule.get("kind")
    if kind == "tool":
        if spec.name != rule.get("tool") or spec.source != rule.get("source"):
            return False
        if spec.module == "fs" and spec.name in ("write", "edit") and workspace and workspace.project:
            target = args.get("path")
            if isinstance(target, str):
                try:
                    if Path(workspace.resolve(target)).is_relative_to(BACKEND_DIR.resolve()):
                        return False
                except Exception:
                    return False
        return True

    if kind == "skill_scripts" and spec.module == "shell":
        command = str(args.get("command") or "").strip()
        info = inspect_verified_skill_script(command, workspace)
        return info is not None and info["skill"] == rule.get("skill")

    if kind == "shell_program" and spec.module == "shell":
        command = str(args.get("command") or "").strip()
        tokens = split_simple_command(command)
        if not tokens:
            return False
        if not all(_is_safe_workspace_arg(t) for t in tokens[1:]):
            return False
        program = Path(tokens[0]).name.casefold().removesuffix(".exe")
        if program != rule.get("program"):
            return False
        # Prevent matching tampered scripts if running python on .skills/
        if program in ("python", "python3") and len(tokens) >= 2:
            arg1 = tokens[1].replace("\\", "/")
            if PurePosixPath(arg1).parts[:1] == (INSTALL_DIR,):
                return inspect_verified_skill_script(command, workspace) is not None
        return True

    return False


def match_session_grant(
    log: list[SessionEvent], spec: ToolSpec, args: dict[str, Any], workspace
) -> dict[str, Any] | None:
    """Return the newest matching session grant rule, or None."""
    for rule in reversed(session_grant_rules(log)):
        if matches_grant_rule(rule, spec, args, workspace):
            return rule
    return None

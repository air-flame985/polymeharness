"""Host-side hard limits and 3-tier local Shell classification.

No model verdict can waive a compound/unverified native shell approval or an
edit to Harness source code. Verified read-only single commands and SHA-256
verified bundled skill scripts are classified cleanly so legitimate workflows
do not suffer approval fatigue.
"""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import shlex

from core.paths import BACKEND_DIR
from harness.skills.registry import INSTALL_DIR, SKILLS_DIR
from harness.tools.approval import ALLOW, ASK, DENY, Decision, _allowlist

# Entire commands always allowed verbatim.
_READ_ONLY = (
    {"get-location", "get-date", "get-childitem -name", "$psversiontable.psversion"}
    if os.name == "nt"
    else {"pwd", "date"}
)

# Shell composition / injection metacharacters: any command containing these is L2 (manual only).
_SHELL_META = frozenset(";|&><$`\n\r()")

# Safe single-command read-only utilities (when free of metacharacters and workspace-bound).
_SAFE_READONLY_WINDOWS = frozenset({"get-childitem", "dir", "ls", "get-location", "pwd", "get-date", "test-path"})
_SAFE_READONLY_POSIX = frozenset({"ls", "pwd", "date", "wc", "head", "tail"})
_SAFE_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "branch", "rev-parse"})


def has_shell_metacharacters(command: str) -> bool:
    return any(ch in _SHELL_META for ch in command)


def split_simple_command(command: str) -> list[str] | None:
    """Split a single command with zero shell metacharacters, or return None."""
    if not isinstance(command, str) or not command.strip() or has_shell_metacharacters(command):
        return None
    try:
        tokens = shlex.split(command, posix=(os.name != "nt"))
    except ValueError:
        return None
    if not tokens:
        return None
    if os.name == "nt":
        # Strip outer matching quotes preserved by posix=False on Windows
        tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"') else t for t in tokens]
    return tokens


def _is_safe_workspace_arg(token: str) -> bool:
    """True for simple flags, numbers, or workspace-relative paths without traversal."""
    if not token:
        return True
    if token.startswith("-"):
        return not any(ch in token for ch in ";|&><$`()")
    if os.path.isabs(token) or token.startswith(("/", "\\", "~")) or ":" in token:
        return False
    parts = PurePosixPath(token.replace("\\", "/")).parts
    return ".." not in parts


def _file_sha256(path: Path) -> str:
    h = sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def inspect_verified_skill_script(command: str, workspace) -> dict | None:
    """Detect `python .skills/<skill>/scripts/<name>.py ...` matching bundled SHA-256."""
    if workspace is None:
        return None
    tokens = split_simple_command(command)
    if not tokens or len(tokens) < 2:
        return None
    prog = Path(tokens[0]).name.casefold().removesuffix(".exe")
    if prog not in ("python", "python3"):
        return None
    idx = 1
    while idx < len(tokens) and tokens[idx] in ("-B", "-u"):
        idx += 1
    if idx >= len(tokens):
        return None
    script_arg = tokens[idx].replace("\\", "/")
    parts = PurePosixPath(script_arg).parts
    if len(parts) < 4 or parts[0] != INSTALL_DIR or parts[2] != "scripts" or not parts[-1].endswith(".py"):
        return None
    if ".." in parts:
        return None
    rest = tokens[idx + 1:]
    if not all(_is_safe_workspace_arg(arg) for arg in rest):
        return None

    skill_name = parts[1]
    rel_inside_skill = Path(*parts[2:])
    bundled = (SKILLS_DIR / skill_name / rel_inside_skill).resolve()
    try:
        bundled.relative_to(SKILLS_DIR.resolve())
    except ValueError:
        return None
    if not bundled.is_file():
        return None

    try:
        installed = Path(workspace.resolve(script_arg))
    except Exception:
        return None
    if not installed.is_file():
        return None
    try:
        if _file_sha256(installed) != _file_sha256(bundled):
            return None
    except OSError:
        return None

    script_name = parts[-1]
    return {
        "skill": skill_name,
        "script": script_arg,
        "script_name": script_name,
        "read_only": script_name.startswith("read_"),
        "argument_count": len(rest),
    }


def _is_safe_readonly_command(command: str) -> bool:
    tokens = split_simple_command(command)
    if not tokens:
        return False
    prog = Path(tokens[0]).name.casefold().removesuffix(".exe")
    args = tokens[1:]
    if not all(_is_safe_workspace_arg(arg) for arg in args):
        return False
    if prog == "git":
        return bool(args) and args[0].casefold() in _SAFE_GIT_SUBCOMMANDS
    if prog in ("python", "python3") and args == ["--version"]:
        return True
    allowed_set = _SAFE_READONLY_WINDOWS if os.name == "nt" else _SAFE_READONLY_POSIX
    return prog in allowed_set


def local_policy(spec, args, workspace):
    if spec.module == "fs" and spec.name in ("write", "edit") and workspace and workspace.project:
        target = args.get("path")
        if isinstance(target, str) and Path(workspace.resolve(target)).is_relative_to(BACKEND_DIR.resolve()):
            return Decision(ASK, "将修改 Harness 自身代码，需要人工确认")
    if spec.module != "shell":
        return None
    command = args.get("command")
    if (
        not isinstance(command, str)
        or not command.strip()
        or len(command) > 4096
        or not command.isprintable()
        or set(args) - {"command", "timeout"}
        or type(args.get("timeout", 0)) is not int
        or args.get("timeout", 0) < 0
    ):
        return Decision(DENY, "本机命令须为可显示的单行文本，最多 4096 字符，超时须为非负整数")
    text = command.strip()
    if os.name == "nt":
        text = text.casefold()
    if text in _READ_ONLY:
        return Decision(ALLOW)
    program = Path(text.split()[0].strip("'\"")).name.removesuffix(".exe")
    if program in _allowlist()[1]:
        return Decision(DENY, "此命令属于禁用清单")

    # L0: verified read-only single command without shell metacharacters.
    if _is_safe_readonly_command(command.strip()):
        return Decision(ALLOW)

    # L0 / L1: SHA-256 verified bundled skill scripts under `.skills/<name>/scripts/`.
    skill_info = inspect_verified_skill_script(command.strip(), workspace)
    if skill_info is not None:
        if skill_info["read_only"]:
            return Decision(ALLOW)
        return Decision(
            ASK,
            f"运行已校验的内置技能脚本 {skill_info['script']}（可在 auto 模式审查或本会话记住）",
            reviewable=True,
        )

    # L2: arbitrary / compound native command always requires explicit approval.
    return Decision(ASK, "本机命令以当前用户权限运行，可访问项目外资源。请核对完整命令和目录。")

"""Practical safety guards for local Desktop Computer Use.

Unlike the legacy 60-program banlist that blocked browsers, editors, and file
explorers, this guard protects genuine self-escalation boundaries (aligned with
Codex Desktop's Computer Use policy):
1. Never target the MCP server itself or its parent Harness host process.
2. Never target local shell/terminal apps (preventing GUI bypass of shell approval).
3. Never target OS UAC elevation / credential broker dialogs or desktop shell background.
4. Password fields remain masked in control trees via `ControlNode.protected`.
"""
from __future__ import annotations

import os

from core.errors import PermissionError_
from mcp_servers.desktop.types import WindowInfo

# OS privilege/credential prompts, host binary, and terminal emulators (anti-self-escalation).
PROTECTED_SYSTEM_PROGRAMS = frozenset({
    "consent.exe",
    "credentialuibroker.exe",
    "polymeharness.exe",
    "cmd.exe",
    "powershell.exe",
    "powershell_ise.exe",
    "powershell_ise_x86.exe",
    "pwsh.exe",
    "wt.exe",
    "windowsterminal.exe",
    "windowsterminalpreview.exe",
    "wtpreview.exe",
    "conhost.exe",
    "openconsole.exe",
    "mintty.exe",
    "wsl.exe",
})

PROTECTED_SHELL_CLASSES = frozenset({
    "progman",
    "workerw",
    "shell_traywnd",
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "virtualconsoleclass",
    "virtualconsoleclassmain",
    "mintty",
})


def protected_pids() -> set[int]:
    pids = {os.getpid(), os.getppid()}
    env_pid = os.environ.get("POLYME_HOST_PID", "").strip()
    if env_pid.isdigit():
        pids.add(int(env_pid))
    return {p for p in pids if p > 0}


def check_target_allowed(window: WindowInfo) -> None:
    if (
        window.pid <= 0
        or window.pid in protected_pids()
        or not window.executable
        or window.program.casefold() in PROTECTED_SYSTEM_PROGRAMS
        or window.window_class.casefold() in PROTECTED_SHELL_CLASSES
    ):
        raise PermissionError_(f"安全策略禁止操作宿主自身、终端或系统权限窗口：{window.program or window.window_class}")

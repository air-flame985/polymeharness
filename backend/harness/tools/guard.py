"""Domain-specific tool guard protocol.

Keeps core tool lifecycle (`harness/tools/lifecycle.py`) and generic MCP
transport (`harness/mcp/provider.py`) free of domain-specific branching.
"""
from __future__ import annotations

from typing import Any, Protocol

from harness.events import SessionEvent
from harness.tools.base import ToolContext, ToolResult, ToolSpec


class ToolGuard(Protocol):
    """Optional policy & lifecycle extension scoped to a tool source/provider."""

    def matches(self, spec: ToolSpec) -> bool:
        """Whether this guard governs `spec`."""
        ...

    def preflight(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        log: list[SessionEvent],
        decision: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Validate arguments before approval or return a forced manual-approval spec.

        May raise `AppError` to short-circuit execution before prompting the user.
        Returning `{"reason": ..., "fields": {...}}` forces manual approval even in auto mode.
        """
        ...

    def approval_extra(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        log: list[SessionEvent],
    ) -> dict[str, Any]:
        """Extra metadata attached to a `tool/approval` event (e.g. target window/control)."""
        ...

    def prepare_context(
        self,
        ctx: ToolContext,
        spec: ToolSpec,
        decision: dict[str, Any],
    ) -> ToolContext:
        """Attach domain-specific approval context (e.g. approving terminal) for one call."""
        ...

    def fast_allow_audit(
        self,
        spec: ToolSpec,
        args: dict[str, Any],
        log: list[SessionEvent],
        user: SessionEvent | None,
        call_seq: int,
        policy_version: str,
        audit: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Return a `tool/auto_review` allow payload if deterministically permitted, else None."""
        ...

    def prepare_call_arguments(
        self,
        remote_name: str,
        kwargs: dict[str, Any],
        ctx: ToolContext,
    ) -> dict[str, Any]:
        """Sanitize or enrich outbound MCP call arguments."""
        ...

    def wrap_call_error(self, remote_name: str, exc: Exception) -> ToolResult:
        """Translate a transport/protocol failure into a `ToolResult`."""
        ...

    def wrap_call_result(
        self,
        remote_name: str,
        payload: dict[str, Any],
        result: ToolResult,
    ) -> ToolResult:
        """Post-process an MCP tool result (e.g. stop turn on unknown delivery)."""
        ...

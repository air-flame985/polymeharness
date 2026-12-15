"""The session-log seam.

`SessionStore` is the interface the rest of the harness talks to. Swapping the
default SQLite implementation for a JSONL one is a one-line change in
`harness/context.py` — nothing else in the subsystem knows where events live.
"""
from typing import Protocol, runtime_checkable

from harness.events import SessionEvent


@runtime_checkable
class SessionStore(Protocol):
    """Append-only event log, addressed by session id."""

    def append(self, session_id: str, type: str, data: dict) -> SessionEvent:
        """Claim the next seq and durably record one event."""
        ...

    def append_many(self, session_id: str, entries: list[tuple[str, dict]], *, runner_seq: int | None = None) -> list[SessionEvent]:
        """Write several events in one transaction, claiming consecutive seqs."""
        ...

    def read(self, session_id: str, after_seq: int = -1) -> list[SessionEvent]:
        """Every event with `seq > after_seq`, in order."""
        ...

    def read_delta(self, session_id: str, after_seq: int) -> tuple[int, list[SessionEvent]]:
        ...

    def next_seq(self, session_id: str) -> int:
        """The seq the next append will claim."""
        ...

    def begin_turn(
        self, session_id: str, user_text: str, *, approval_mode: str | None = None, attachments=None,
    ) -> list[SessionEvent]:
        """Start a turn atomically, only if the preceding turn has ended."""
        ...

    def begin_system_turn(
        self, session_id: str, content: str, *, meta: dict | None = None,
    ) -> list[SessionEvent]:
        """Start a system-triggered notification turn atomically when idle."""
        ...

    def claim_approval(
        self, session_id: str, approval_seq: int, approved: bool, *, grant_rule: dict | None = None
    ) -> tuple[SessionEvent, SessionEvent]:
        """Consume the current approval and return it with the committed decision."""
        ...

    def abort_turn(
        self, session_id: str, running_seq: int, *, confirm_inactive: bool = False,
    ) -> SessionEvent:
        """Close a confirmed abandoned run at its current execution marker."""
        ...

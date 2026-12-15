from core.errors import ConflictError
from harness import events as ev


TRANSITIONS = {
    ("idle", ev.TURN_START): "running",
    ("error", ev.TURN_START): "running",
    ("running", ev.TOOL_APPROVAL): "awaiting_approval",
    ("awaiting_approval", ev.TOOL_APPROVAL_DECISION): "running",
}


def transition(state, kind, data):
    if kind == ev.TURN_END and state == "running":
        outcome = data.get("outcome")
        if outcome in ("complete", "interrupted", "stopped", "error"):
            return "error" if outcome == "error" else "idle"
    target = TRANSITIONS.get((state, kind))
    if not target:
        raise ConflictError(f"非法状态迁移：{state} → {kind}")
    return target

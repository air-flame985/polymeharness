import asyncio
from contextlib import contextmanager
from copy import copy
from dataclasses import replace

from core.errors import ConflictError
from harness import events as ev
from harness.loop import interrupt


@contextmanager
def turn_scope(context, runner_seq, *, accepts_input=True):
    active = copy(context)
    active.runner_seq = runner_seq
    active.tool_context = replace(context.tool_context, emit=active.emit)
    token = interrupt.begin(active.session_id, accepts_input=accepts_input)
    token.runner_seq = runner_seq
    try:
        if accepts_input is None:
            start = next(event for event in reversed(active.view.sync()) if event.type == ev.TURN_START)
            token.accepts_input = start.data.get("trigger") != "system"
        yield active
    except BaseException as error:
        stopped = isinstance(error, (asyncio.CancelledError, GeneratorExit))
        reason = "cancelled" if stopped else type(error).__name__
        try:
            # Unapplied steering already lives in `user/steer` for audit; do not
            # promote it into `user/message` when the turn is cancelled or errored.
            active.emit_many([
                (ev.AGENT_INTERRUPT if stopped else ev.AGENT_ERROR, {"where": reason, "message": reason}),
                (ev.TURN_END, {"outcome": "interrupted" if stopped else "error", "reason": reason}),
            ])
        except ConflictError:
            pass
        raise
    finally:
        interrupt.finish(active.session_id, token)

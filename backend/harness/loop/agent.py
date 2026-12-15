"""The agent loop: turn and step semantics over an append-only log.

Produces events and knows nothing about HTTP — SSE framing is the router's job.
That separation is what lets `tools/harness_probe.py` drive a complete run with
no server in sight.

Invariant: every event is written to the store *before* it is yielded. A client
that disconnects mid-turn loses the stream, never the history.
"""
import asyncio
import time
from typing import AsyncIterator

from core.errors import AppError, UpstreamError
from core.config import get_settings
from harness import events as ev
from harness.events import SessionEvent
from harness.loop import interrupt
from harness.loop.turn import turn_scope
from harness.loop.hooks import PRE_STEP
from harness.session.compaction import maybe_compact
from harness.session.projection import logged_system_prompt
from harness.tools.lifecycle import ApprovalRequest, INTERRUPTED_RESULT, model_input, resume_call, run_call

# Streamed fragments are logged for replay fidelity, but a model emits them one
# token at a time and a commit each would cost an fsync per token — measured at
# roughly a fifth of a long turn's wall clock. They are buffered and written in
# bursts instead: whichever of these two limits comes first, so throughput
# improves without the text visibly stalling on its way to the browser.
CHUNK_FLUSH_SIZE = 32
CHUNK_FLUSH_SECONDS = 0.15


def _apply_steering(hctx):
    queue = interrupt.consume(hctx.session_id)
    if not queue:
        return
    log = hctx.view.sync()
    entries = []
    # Protocol requires one reply per original tool call, including skipped ones.
    for event in reversed(log):
        if event.type in (ev.TURN_START, ev.USER_MESSAGE):
            break
        if event.type == ev.ASSISTANT_MESSAGE:
            for call in _pending_calls(log):
                entries.append((ev.TOOL_RESULT, {
                    "tool_call_id": call["id"], "name": call["function"]["name"],
                    "content": "用户补充了指令，尚未执行此调用。", "is_error": True,
                }))
            break
    entries.extend((ev.USER_MESSAGE, {**e.data, "steer_seq": e.seq}) for e in queue)
    hctx.emit_many(entries)


async def run_turn(hctx, user_text: str = "", *, attachments=None, approval_mode: str | None = None) -> AsyncIterator[SessionEvent]:
    """Start a new turn from user input."""
    options = {"approval_mode": approval_mode} if approval_mode is not None else {}
    if attachments:
        options["attachments"] = attachments
    opening = hctx.store.begin_turn(hctx.session_id, user_text, **options)
    with turn_scope(hctx, opening[-1].seq) as hctx:
        for event in opening:
            yield event

        async for event in _drive(hctx):
            yield event


async def run_system_turn(
    hctx, content: str, *, meta: dict | None = None,
) -> AsyncIterator[SessionEvent]:
    """Start a system-triggered turn (e.g. background subagent completion).

    Persists `system/notification` + `turn/start` before yielding anything, so
    every model-visible notification is logged and Auto review treats this turn
    as lacking direct user intent (falling back to manual approval).
    """
    opening = hctx.store.begin_system_turn(hctx.session_id, content, meta=meta)
    with turn_scope(hctx, opening[-1].seq, accepts_input=False) as hctx:
        for event in opening:
            yield event

        async for event in _drive(hctx):
            yield event


async def resume_turn(
    hctx, approval_seq: int, approved: bool, *, terminal=None, grant_rule: dict | None = None
) -> AsyncIterator[SessionEvent]:
    """Continue only after atomically consuming the current approval."""
    approval, decision = hctx.store.claim_approval(
        hctx.session_id, approval_seq, approved, grant_rule=grant_rule
    )
    data = approval.data
    with turn_scope(hctx, decision.seq, accepts_input=None) as hctx:
        yield decision
        authorized = dict(decision.data, terminal=terminal)
        async for event in resume_call(hctx, data, authorized):
            if isinstance(event, ApprovalRequest):
                if interrupt.is_set(hctx.session_id):
                    break
                yield hctx.emit(ev.TOOL_APPROVAL, event.data)
                return
            yield event
            if event.type == ev.AGENT_INTERRUPT or event.data.get("stops_turn"):
                if interrupt.pending(hctx.session_id) and _can_replan(event):
                    break
                yield hctx.emit(ev.TURN_END, {"outcome": "interrupted" if interrupt.is_set(hctx.session_id) else "stopped"})
                return

        # Other calls from the same assistant message may still be waiting.
        async for event in _run_pending_calls(hctx):
            if isinstance(event, ApprovalRequest):
                if interrupt.is_set(hctx.session_id):
                    break
                yield hctx.emit(ev.TOOL_APPROVAL, event.data)
                return
            yield event
            if event.type == ev.AGENT_INTERRUPT or (
                event.type == ev.TOOL_RESULT and event.data.get("stops_turn")
            ):
                if interrupt.pending(hctx.session_id) and _can_replan(event):
                    break
                yield hctx.emit(ev.TURN_END, {"outcome": "interrupted" if interrupt.is_set(hctx.session_id) else "stopped"})
                return
        log = hctx.view.sync()
        start = next(e.seq for e in reversed(log) if e.type == ev.TURN_START)
        next_step = sum(e.type == ev.STEP_START and e.seq > start for e in log)
        async for event in _drive(hctx, next_step):
            yield event


def _can_replan(event):
    return event.type == ev.AGENT_INTERRUPT or event.data.get("content") == INTERRUPTED_RESULT


def step_budget(hctx):
    """Turn step budget configured on the active context."""
    return hctx.max_steps


async def _drive(hctx, next_step: int = 0) -> AsyncIterator[SessionEvent]:
    """Step until the model stops asking for anything."""
    outcome = "complete"
    step = next_step - 1
    while step + 1 < step_budget(hctx):
        step += 1
        _apply_steering(hctx)
        if interrupt.is_set(hctx.session_id):
            yield hctx.emit(ev.AGENT_INTERRUPT, {"where": "step-boundary"})
            break

        rejection = hctx.hooks.emit(PRE_STEP, hctx, step)
        if rejection:
            outcome = "error"
            yield hctx.emit(ev.AGENT_ERROR, {"message": str(rejection), "stage": "pre-step"})
            break

        yield hctx.emit(ev.STEP_START, {"step": step})

        try:
            result = None
            async for event in _request_model(hctx):
                if isinstance(event, SessionEvent):
                    yield event
                else:
                    result = event          # the assembled LLMResult
        except AppError as e:
            outcome = "error"
            yield hctx.emit(ev.AGENT_ERROR, {"message": e.message, "stage": "request"})
            break

        if result is None or interrupt.is_set(hctx.session_id):
            yield hctx.emit(ev.STEP_END, {"step": step, "stopped": True})
            if interrupt.pending(hctx.session_id):
                continue
            break

        tool_calls = [c.to_wire() for c in result.tool_calls]
        yield hctx.emit(ev.ASSISTANT_MESSAGE, {
            "content": result.content,
            "reasoning": result.reasoning,
            "tool_calls": tool_calls,
            "finish_reason": result.finish_reason,
        })
        yield hctx.emit(ev.LLM_USAGE, result.usage.to_dict())

        if not tool_calls:
            yield hctx.emit(ev.STEP_END, {"step": step})
            if interrupt.pending(hctx.session_id):
                continue
            break

        halted = False
        can_replan = True
        async for event in _run_pending_calls(hctx):
            if isinstance(event, ApprovalRequest):
                if interrupt.is_set(hctx.session_id):
                    halted = True
                    break
                # The approval becomes actionable only after the step stops writing.
                yield hctx.emit(ev.STEP_END, {"step": step, "stopped": True})
                yield hctx.emit(ev.TOOL_APPROVAL, event.data)
                return
            yield event
            if event.type == ev.AGENT_INTERRUPT:
                halted = True
            elif event.type == ev.TOOL_RESULT and event.data.get("stops_turn"):
                halted = True
                outcome = "stopped"
                can_replan = _can_replan(event)

        yield hctx.emit(ev.STEP_END, {"step": step, "stopped": halted})
        if halted and not (can_replan and interrupt.pending(hctx.session_id)):
            break
    else:
        _apply_steering(hctx)
        outcome = "error"
        yield hctx.emit(ev.AGENT_ERROR, {
            "message": f"已达到本轮最大步数 {step_budget(hctx)}，已停止",
            "stage": "max-steps",
        })

    if interrupt.is_set(hctx.session_id):
        outcome = "interrupted"
        last = hctx.view.sync()
        boundary = next(e.type for e in reversed(last)
                        if e.type in (ev.AGENT_INTERRUPT, ev.STEP_START, ev.TURN_START))
        if boundary != ev.AGENT_INTERRUPT:
            yield hctx.emit(ev.AGENT_INTERRUPT, {"where": "turn-end"})
    yield hctx.emit(ev.TURN_END, {"outcome": outcome})


async def _request_model(hctx):
    """Stream one model response, yielding chunk events then the LLMResult."""
    try:
        log = await interrupt.wait(hctx.session_id, maybe_compact(
            hctx, hctx.view.sync(), hctx.context_budget))
    except interrupt.Interrupted:
        yield hctx.emit(ev.AGENT_INTERRUPT, {"where": "compaction", "steering": interrupt.pending(hctx.session_id)})
        return

    # Record the system prompt whenever it differs from the last one logged —
    # which happens on the first request of a session, the first request of a
    # new day (the runtime block carries the date), and after `system.md` is
    # edited. Writing it only on change keeps the log small while making every
    # request reconstructable, including which prompt was in force when.
    snapshot = _snapshot_prompt(hctx, log)
    if snapshot is not None:
        log = log + [snapshot]
        yield snapshot

    messages, schemas = model_input(hctx, log)
    buffer: list[tuple[str, dict]] = []
    last_flush = time.monotonic()

    stream = hctx.llm.stream(messages, tools=schemas)
    while True:
        try:
            delta = await interrupt.wait(hctx.session_id, anext(stream))
        except asyncio.CancelledError:
            hctx.emit_many(buffer)
            raise
        except StopAsyncIteration as error:
            raise UpstreamError("模型流未返回最终结果") from error
        except interrupt.Interrupted:
            for event in hctx.emit_many(buffer):
                yield event
            yield hctx.emit(ev.AGENT_INTERRUPT, {"where": "stream", "steering": interrupt.pending(hctx.session_id)})
            return
        if delta.result is not None:
            # The assembled message must never be logged before the fragments
            # it was built from, so drain first.
            for event in hctx.emit_many(buffer):
                yield event
            yield delta.result
            return

        # Raw fragments are logged so a replay reproduces the stream exactly.
        buffer.append((ev.ASSISTANT_CHUNK, {
            "delta": delta.content,
            "reasoning": delta.reasoning,
        }))
        now = time.monotonic()
        if len(buffer) >= CHUNK_FLUSH_SIZE or now - last_flush >= CHUNK_FLUSH_SECONDS:
            for event in hctx.emit_many(buffer):
                yield event
            buffer.clear()
            last_flush = now

        if interrupt.is_set(hctx.session_id):
            for event in hctx.emit_many(buffer):
                yield event
            yield hctx.emit(ev.AGENT_INTERRUPT, {"where": "stream", "steering": interrupt.pending(hctx.session_id)})
            return


async def _run_pending_calls(hctx) -> AsyncIterator[SessionEvent | ApprovalRequest]:
    """Execute every tool call from the latest assistant message still lacking a result."""
    while True:
        log = hctx.view.sync()
        pending = _pending_calls(log)
        if not pending:
            return

        call = pending[0]
        if interrupt.pending(hctx.session_id):
            return
        if interrupt.is_set(hctx.session_id):
            yield hctx.emit(ev.TOOL_RESULT, {
                "tool_call_id": call.get("id", ""),
                "name": call.get("function", {}).get("name", ""),
                "content": INTERRUPTED_RESULT,
                "is_error": True,
            })
            yield hctx.emit(ev.AGENT_INTERRUPT, {"where": "tool"})
            return

        async for event in run_call(hctx, call, log):
            yield event
            if isinstance(event, ApprovalRequest) or (
                event.type == ev.TOOL_RESULT and event.data.get("stops_turn")
            ):
                return


def _snapshot_prompt(hctx, log: list[SessionEvent]) -> SessionEvent | None:
    """Log the current system prompt if the log does not already end with it."""
    if logged_system_prompt(log) == hctx.system_prompt:
        return None
    return hctx.emit(ev.CONFIG_CHANGE, {"system_prompt": hctx.system_prompt})


def _pending_calls(log: list[SessionEvent]) -> list[dict]:
    """Tool calls from the last assistant message that have no result yet."""
    calls: list[dict] = []
    assistant_seq = -1
    for event in reversed(log):
        if event.type == ev.ASSISTANT_MESSAGE:
            calls = event.data.get("tool_calls") or []
            assistant_seq = event.seq
            break

    settled = {
        e.data.get("tool_call_id")
        for e in log
        if e.seq > assistant_seq and e.type in (ev.TOOL_RESULT, ev.TOOL_APPROVAL)
    }
    return [c for c in calls if c.get("id") not in settled]

"""Single-runner signals. Only the foreground REPL can submit steering."""
import asyncio
from dataclasses import dataclass, field

from harness import events as ev


@dataclass
class Token:
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: bool = False
    runner_seq: int = -1
    steering: list = field(default_factory=list)
    accepts_input: bool = True


_tokens: dict[str, Token] = {}


def begin(session_id, *, accepts_input=True):
    token = Token(accepts_input=accepts_input)
    _tokens[session_id] = token
    return token


def request(session_id):
    token = _tokens.get(session_id)
    if token is None:
        return False
    token.stopped = True
    token.wake.set()
    return True


def accepts_steering(session_id):
    token = _tokens.get(session_id)
    return bool(token and token.accepts_input and not token.stopped)


def steer(hctx, text, attachments=None):
    if not accepts_steering(hctx.session_id) or not (text.strip() or attachments):
        return False
    token = _tokens[hctx.session_id]
    # Log arrival now, but project it only after settling the active tool result.
    message = {"content": text.strip()}
    if attachments:
        message["attachments"] = attachments
    event = hctx.emit(ev.USER_STEER, message)
    token.steering.append(event)
    token.wake.set()
    return True


def pending(session_id):
    token = _tokens.get(session_id)
    return bool(token and token.steering and not token.stopped)


def consume(session_id):
    token = _tokens[session_id]
    if not pending(session_id):
        return []
    queue, token.steering = token.steering, []
    token.wake.clear()
    return queue


def is_set(session_id):
    token = _tokens.get(session_id)
    return bool(token and token.wake.is_set())


def finish(session_id, token):
    if _tokens.get(session_id) is token:
        _tokens.pop(session_id, None)


class Interrupted(Exception):
    pass


async def wait(session_id, operation):
    """Race cancellable I/O with stop or steering. Drain both tasks before returning."""
    token = _tokens.get(session_id)
    if not token:
        return await operation
    task = asyncio.ensure_future(operation)
    if token.wake.is_set():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise Interrupted
    signal = asyncio.create_task(token.wake.wait())
    try:
        await asyncio.wait((task, signal), return_when=asyncio.FIRST_COMPLETED)
        if token.wake.is_set():
            raise Interrupted
        return task.result()
    finally:
        for future in (signal, task):
            if not future.done():
                future.cancel()
        await asyncio.gather(signal, task, return_exceptions=True)

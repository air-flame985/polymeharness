"""Event-sourced background subagent jobs and pending notification derivation.

Live asyncio tasks live here for the lifetime of an interactive session, while
durable state (start, completion report, delivery) lives in the parent's
append-only SQLite event log. Restarting or resuming a session can therefore
recover undelivered completions without ever notifying twice.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from harness import events as ev
from harness.events import SessionEvent
from harness.loop import interrupt
from harness.session import manager

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "running": "运行中",
    "completed": "已完成",
    "failed": "执行失败",
    "killed": "已终止",
}


@dataclass
class BackgroundJob:
    job_id: str
    child_session_id: str
    agent: str
    task: str
    started_at: float = field(default_factory=time.monotonic)
    status: str = "running"
    steps: int = 0
    stopped: str = ""
    report: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    end_seq: int | None = None
    killed_requested: bool = False
    _task: asyncio.Task | None = field(default=None, repr=False)


class JobRegistry:
    """Session-scoped registry of live background subagent tasks."""

    def __init__(self, session_id: str):
        self.session_id = session_id
        self._jobs: dict[str, BackgroundJob] = {}
        self._tasks: set[asyncio.Task] = set()

    def spawn_subagent(
        self,
        runner: Callable[[], Awaitable[dict[str, Any]]],
        report_builder: Callable[[dict[str, Any], dict[str, Any]], str],
        *,
        emit: Callable[[str, dict[str, Any]], SessionEvent] | None,
        child_session_id: str,
        agent: str,
        task: str,
    ) -> BackgroundJob:
        job_id = "a" + uuid.uuid4().hex[:8]
        if emit is not None:
            emit(ev.SUBAGENT_START, {
                "child_session_id": child_session_id,
                "agent": agent,
                "task": task,
                "job_id": job_id,
                "background": True,
            })

        job = BackgroundJob(
            job_id=job_id,
            child_session_id=child_session_id,
            agent=agent,
            task=task,
        )
        self._jobs[job_id] = job

        async def _drive_job() -> None:
            outcome: dict[str, Any] = {"answer": "", "stopped": "", "steps": 0}
            failed = False
            try:
                outcome = await runner()
            except asyncio.CancelledError:
                job.killed_requested = True
                outcome["stopped"] = outcome.get("stopped") or "后台子代理被终止"
            except Exception as exc:
                logger.exception("[harness] background subagent %s failed", child_session_id)
                failed = True
                outcome["stopped"] = outcome.get("stopped") or f"{exc.__class__.__name__}: {exc}"
            finally:
                manager.mark_abandoned_turn(child_session_id)

            usage = manager.usage_summary(child_session_id)
            if job.killed_requested:
                status = "killed"
                outcome["stopped"] = outcome.get("stopped") or "用户终止了该后台子代理"
            elif failed or (not outcome.get("answer") and outcome.get("stopped")):
                status = "failed"
            else:
                status = "completed"

            report = report_builder(outcome, usage)
            job.steps = int(outcome.get("steps", 0))
            job.stopped = str(outcome.get("stopped") or "")
            job.usage = usage
            job.report = report
            job.status = status

            if emit is not None:
                try:
                    end_event = emit(ev.SUBAGENT_END, {
                        "child_session_id": child_session_id,
                        "agent": agent,
                        "task": task,
                        "job_id": job_id,
                        "background": True,
                        "status": status,
                        "steps": job.steps,
                        "stopped": job.stopped,
                        "usage": usage,
                        "report": report,
                    })
                    job.end_seq = end_event.seq
                except Exception:
                    logger.exception("[harness] could not record background subagent/end for %s", job_id)

        handle = asyncio.create_task(_drive_job(), name=f"subagent-{job_id}")
        job._task = handle
        self._tasks.add(handle)
        handle.add_done_callback(self._tasks.discard)
        return job

    def get(self, identifier: str) -> BackgroundJob | None:
        key = (identifier or "").strip()
        if not key:
            return None
        if key in self._jobs:
            return self._jobs[key]
        matches = [
            job for job in self._jobs.values()
            if job.job_id.startswith(key) or job.child_session_id.startswith(key)
        ]
        return matches[0] if len(matches) == 1 else None

    def list(self) -> list[BackgroundJob]:
        return list(self._jobs.values())

    def running(self) -> list[BackgroundJob]:
        return [job for job in self._jobs.values() if job.status == "running"]

    def kill(self, identifier: str) -> BackgroundJob | None:
        job = self.get(identifier)
        if job is None or job.status != "running":
            return None
        job.killed_requested = True
        interrupt.request(job.child_session_id)
        return job

    async def shutdown(self, timeout: float = 3.0) -> int:
        active = self.running()
        if not active:
            return 0
        tasks: list[asyncio.Task] = []
        for job in active:
            job.killed_requested = True
            interrupt.request(job.child_session_id)
            if job._task is not None and not job._task.done():
                tasks.append(job._task)

        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        for job in active:
            manager.mark_abandoned_turn(job.child_session_id)
        return len(active)


def pending_subagent_notifications(log: list[SessionEvent]) -> list[SessionEvent]:
    """Derive undelivered background `subagent/end` events directly from the log."""
    seed_seq = -1
    for event in reversed(log):
        if event.type == ev.SESSION_END_SEED:
            seed_seq = event.seq
            break

    delivered: set[int] = set()
    candidates: list[SessionEvent] = []
    for event in log:
        if event.seq <= seed_seq:
            continue
        if event.type == ev.SYSTEM_NOTIFICATION:
            delivered.update(event.data.get("subagent_end_seqs") or ())
        elif event.type == ev.SUBAGENT_END and event.data.get("background") is True:
            candidates.append(event)

    return [event for event in candidates if event.seq not in delivered]


def format_subagent_notification(end_events: list[SessionEvent]) -> tuple[str, dict[str, Any]]:
    """Build the durable notification text and audit metadata for completed background subagents."""
    blocks: list[str] = []
    for event in end_events:
        data = event.data
        agent = data.get("agent", "subagent")
        job_id = data.get("job_id", "")
        child_id = str(data.get("child_session_id", ""))[:8]
        status = STATUS_LABELS.get(str(data.get("status", "completed")), str(data.get("status", "")))
        task = str(data.get("task", "")).strip()
        report = str(data.get("report", "")).strip() or "（无输出报告）"
        header = f"后台子代理 {agent}（job {job_id or child_id}，子会话 {child_id}）{status}。"
        parts = [header]
        if task:
            parts.append(f"任务：{task}")
        parts.append(f"结论：\n{report}")
        blocks.append("\n".join(parts))

    content = "\n\n---\n\n".join(blocks)
    meta = {
        "source": "subagent",
        "subagent_end_seqs": [event.seq for event in end_events],
        "child_session_ids": [event.data.get("child_session_id", "") for event in end_events],
        "job_ids": [event.data.get("job_id", "") for event in end_events],
    }
    return content, meta

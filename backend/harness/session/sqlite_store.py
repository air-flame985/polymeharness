"""Default `SessionStore`: the project's SQLAlchemy database.

Each call opens and closes its own short DB session. An agent turn can run for
minutes, and holding one connection open across it would pin a SQLite writer
for the whole run — appends are independent commits anyway, which is exactly
what an append-only log wants.
"""
import json
import logging

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from core.database import SessionLocal
from core.errors import ConflictError, NotFoundError, ValidationError
from harness import events as ev
from harness.events import SessionEvent, now_ms
from harness.session.runner import current_runner, require_exited_runner
from harness.session.state import transition
from harness.session.view import PRUNABLE
from models.harness import HarnessEvent, HarnessSession

logger = logging.getLogger(__name__)

# A concurrent append can lose the race for a seq. The unique index turns that
# into an IntegrityError rather than a silently interleaved log, so retry.
MAX_SEQ_RETRIES = 5


class SqliteSessionStore:
    """Append-only log backed by the `harness_events` table."""

    def __init__(self, session_factory: sessionmaker = SessionLocal):
        self._session_factory = session_factory

    def begin_turn(
        self, session_id: str, user_text: str, *, approval_mode: str | None = None, attachments=None,
    ) -> list[SessionEvent]:
        if approval_mode not in (None, "manual", "auto"):
            raise ValidationError("审批模式必须为 manual 或 auto")
        with self._session_factory.begin() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            marker = self._turn_marker(db, session_id)
            if marker is not None and marker.type not in (ev.TURN_END, ev.SESSION_END_SEED):
                if marker.type == ev.TOOL_APPROVAL:
                    raise ConflictError("上一轮尚未结束，请先处理待审批项或查看事件日志")
                raise ConflictError(
                    f"上一轮尚未结束，请查看事件日志；确认原进程已退出后可用 abort-turn，当前执行序号为 {marker.seq}"
                )
            self._advance(db, session_id, ev.TURN_START, {})
            start = self._next_seq(db, session_id)
            message = {"content": user_text}
            if attachments:
                message["attachments"] = attachments
            entries = [(ev.USER_MESSAGE, message)] if user_text or attachments else []
            turn_data = {"runner": current_runner()}
            if approval_mode is not None:
                turn_data["approval_mode"] = approval_mode
            entries.append((ev.TURN_START, turn_data))
            events = [
                self._insert(db, session_id, start + i, kind, data)
                for i, (kind, data) in enumerate(entries)
            ]
        return events

    def begin_system_turn(
        self, session_id: str, content: str, *, meta: dict | None = None,
    ) -> list[SessionEvent]:
        """Start a system notification turn only when idle and not already delivered."""
        if not isinstance(content, str) or not content.strip():
            raise ValidationError("系统通知内容不能为空")
        payload = {"content": content, **(meta or {})}
        wanted_seqs = set(payload.get("subagent_end_seqs") or ())
        with self._session_factory.begin() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            marker = self._turn_marker(db, session_id)
            if marker is not None and marker.type not in (ev.TURN_END, ev.SESSION_END_SEED):
                if marker.type == ev.TOOL_APPROVAL:
                    raise ConflictError("当前存在待审批项，暂不投递系统通知")
                raise ConflictError(f"当前回合尚未结束（执行序号 {marker.seq}），暂不投递系统通知")
            if wanted_seqs:
                seed_seq = db.scalar(
                    select(HarnessEvent.seq)
                    .where(
                        HarnessEvent.session_id == session_id,
                        HarnessEvent.type == ev.SESSION_END_SEED,
                    )
                    .order_by(HarnessEvent.seq.desc())
                    .limit(1)
                )
                prior_query = select(HarnessEvent).where(
                    HarnessEvent.session_id == session_id,
                    HarnessEvent.type == ev.SYSTEM_NOTIFICATION,
                )
                if seed_seq is not None:
                    prior_query = prior_query.where(HarnessEvent.seq > seed_seq)
                delivered: set[int] = set()
                for row in db.scalars(prior_query):
                    delivered.update(_to_event(row).data.get("subagent_end_seqs") or ())
                if wanted_seqs & delivered:
                    raise ConflictError("该后台任务结果已经通知过当前会话")
            self._advance(db, session_id, ev.TURN_START, {})
            start = self._next_seq(db, session_id)
            entries = [
                (ev.SYSTEM_NOTIFICATION, payload),
                (ev.TURN_START, {"runner": current_runner(), "trigger": "system"}),
            ]
            events = [
                self._insert(db, session_id, start + i, kind, data)
                for i, (kind, data) in enumerate(entries)
            ]
        return events

    def claim_approval(
        self, session_id: str, approval_seq: int, approved: bool, *, grant_rule: dict | None = None
    ) -> tuple[SessionEvent, SessionEvent]:
        # Take the SQLite writer lock before checking the log. A second process
        # can only check after the first decision commits, before either executes
        # a tool. Never keep a DB transaction open during a tool or model call.
        with self._session_factory.begin() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            marker = self._turn_marker(db, session_id)
            if marker is None or marker.type != ev.TOOL_APPROVAL or marker.seq != approval_seq:
                raise ConflictError(f"审批 #{approval_seq} 不是当前待审批项，或已经处理")

            approval = _to_event(marker)
            results_since_approval = db.scalars(select(HarnessEvent).where(
                HarnessEvent.session_id == session_id,
                HarnessEvent.seq > approval.seq,
                HarnessEvent.type == ev.TOOL_RESULT,
            ))
            if any(
                _to_event(result).data.get("tool_call_id") == approval.data["tool_call_id"]
                for result in results_since_approval
            ):
                raise ConflictError(f"审批 #{approval_seq} 对应的工具调用已经结束")
            decision_payload = {
                "approval_seq": approval.seq,
                "tool_call_id": approval.data["tool_call_id"],
                "name": approval.data["name"],
                "approved": approved,
                "runner": current_runner(),
            }
            if approved and isinstance(grant_rule, dict) and grant_rule.get("kind"):
                decision_payload["grant_rule"] = grant_rule
            decision = self._insert(
                db, session_id, self._next_seq(db, session_id), ev.TOOL_APPROVAL_DECISION,
                decision_payload,
            )
            self._advance(db, session_id, ev.TOOL_APPROVAL_DECISION, decision.data)
        return approval, decision

    def abort_turn(
        self, session_id: str, running_seq: int, *, confirm_inactive: bool = False,
    ) -> SessionEvent:
        """End the named abandoned run without attempting to resume any call."""
        with self._session_factory.begin() as db:
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            marker = self._turn_marker(db, session_id)
            if marker is None or marker.type not in (ev.TURN_START, ev.TOOL_APPROVAL_DECISION):
                raise ConflictError("此会话没有可结束的运行中回合，待审批项请使用 approve 或 deny")
            if marker.seq != running_seq:
                raise ConflictError(f"运行标记已变更，请重新查看事件日志（当前序号 {marker.seq}）")

            try:
                data = json.loads(marker.data)
            except (TypeError, ValueError) as error:
                raise ConflictError("执行记录损坏，无法确认原进程") from error
            if not isinstance(data, dict):
                raise ConflictError("执行记录损坏，无法确认原进程")
            if "runner" in data:
                runner = data["runner"]
                if not isinstance(runner, dict):
                    raise ConflictError("执行进程记录无效，未结束回合")
                require_exited_runner(runner)
            elif not confirm_inactive:
                raise ConflictError(
                    "旧记录没有执行进程信息，请自行确认原进程已退出、核对工具结果后加 --confirm-inactive"
                )

            seq = self._next_seq(db, session_id)
            event = self._insert(db, session_id, seq, ev.TURN_END, {
                "outcome": "error",
                "reason": ev.ABANDONED_TURN,
                "running_seq": running_seq,
                "recovery": "runner_exited" if "runner" in data else "legacy_operator_confirmed",
            })
            self._advance(db, session_id, ev.TURN_END, event.data)
        return event

    @staticmethod
    def _turn_marker(db, session_id: str) -> HarnessEvent | None:
        return db.scalar(
            select(HarnessEvent)
            .where(HarnessEvent.session_id == session_id, HarnessEvent.type.in_(ev.TURN_STATE_TYPES))
            .order_by(HarnessEvent.seq.desc())
            .limit(1)
        )

    @staticmethod
    def _insert(db, session_id: str, seq: int, kind: str, data: dict) -> SessionEvent:
        timestamp = now_ms()
        db.add(HarnessEvent(
            session_id=session_id, seq=seq, type=kind, time=timestamp,
            data=json.dumps(data, ensure_ascii=False),
        ))
        return SessionEvent(type=kind, seq=seq, time=timestamp, data=data)

    @staticmethod
    def _advance(db, session_id, kind, data):
        current = db.scalar(select(HarnessSession.status).where(HarnessSession.id == session_id))
        if current is None:
            raise NotFoundError(f"会话不存在：{session_id}")
        status = transition(current, kind, data)
        result = db.execute(update(HarnessSession).where(
            HarnessSession.id == session_id,
        ).values(status=status))
        if not result.rowcount:
            raise NotFoundError(f"会话不存在：{session_id}")

    def append(self, session_id: str, type: str, data: dict) -> SessionEvent:
        return self.append_many(session_id, [(type, data)])[0]

    def append_many(self, session_id: str, entries: list[tuple[str, dict]], *, runner_seq=None) -> list[SessionEvent]:
        """Write several events in one transaction, claiming consecutive seqs."""
        if not entries:
            return []

        time_ms = now_ms()
        for _ in range(MAX_SEQ_RETRIES):
            with self._session_factory() as db:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                if runner_seq is not None:
                    marker = self._turn_marker(db, session_id)
                    if not marker or marker.seq != runner_seq or marker.type not in (ev.TURN_START, ev.TOOL_APPROVAL_DECISION):
                        raise ConflictError("回合执行权已变更")
                for kind, payload in entries:
                    if kind == ev.TOOL_APPROVAL_DECISION:
                        raise ConflictError("请使用 claim_approval")
                    if kind in (ev.TURN_START, ev.TOOL_APPROVAL, ev.TURN_END):
                        self._advance(db, session_id, kind, payload)
                start = self._next_seq(db, session_id)
                db.add_all([
                    HarnessEvent(
                        session_id=session_id, seq=start + i, type=type, time=time_ms,
                        data=json.dumps(data, ensure_ascii=False, default=str),
                    )
                    for i, (type, data) in enumerate(entries)
                ])
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    logger.debug("[harness] seq block from %s taken, retrying", start)
                    continue
                return [
                    SessionEvent(type=type, seq=start + i, time=time_ms, data=data)
                    for i, (type, data) in enumerate(entries)
                ]

        raise ConflictError(f"事件写入失败：会话 {session_id} 序号冲突未能解决")

    def read(self, session_id: str, after_seq: int = -1) -> list[SessionEvent]:
        with self._session_factory() as db:
            rows = (
                db.query(HarnessEvent)
                .filter(HarnessEvent.session_id == session_id, HarnessEvent.seq > after_seq)
                .order_by(HarnessEvent.seq)
                .all()
            )
            return [_to_event(r) for r in rows]

    def session_start(self, session_id):
        with self._session_factory() as db:
            row = db.scalar(select(HarnessEvent).where(
                HarnessEvent.session_id == session_id, HarnessEvent.type == ev.SESSION_START,
            ).order_by(HarnessEvent.seq).limit(1))
            return [_to_event(row)] if row else []

    def read_delta(self, session_id, after_seq):
        with self._session_factory() as db:
            high = self._next_seq(db, session_id) - 1
            if high <= after_seq:
                return after_seq, []
            query = select(
                HarnessEvent.session_id, HarnessEvent.seq, HarnessEvent.type,
                HarnessEvent.time, HarnessEvent.data,
            ).where(
                HarnessEvent.session_id == session_id,
                HarnessEvent.seq > after_seq,
                HarnessEvent.seq <= high,
                HarnessEvent.type != ev.ASSISTANT_CHUNK,
            ).order_by(HarnessEvent.seq).execution_options(yield_per=512)
            if after_seq < 0:
                latest = select(HarnessEvent).where(
                    HarnessEvent.session_id == session_id, HarnessEvent.seq <= high,
                ).order_by(HarnessEvent.seq.desc()).limit(1)
                checkpoint = db.scalar(latest.where(HarnessEvent.type == ev.COMPACTION_SUMMARY))
                if checkpoint:
                    closed = db.scalar(latest.where(HarnessEvent.type == ev.TURN_END))
                    if closed:
                        cut = min(closed.seq, _to_event(checkpoint).data.get("covers_to_seq", -1))
                        query = query.where((HarnessEvent.seq > cut) | HarnessEvent.type.not_in(PRUNABLE))
            return high, [_to_event(row) for row in db.execute(query)]

    def next_seq(self, session_id: str) -> int:
        with self._session_factory() as db:
            return self._next_seq(db, session_id)

    @staticmethod
    def _next_seq(db, session_id: str) -> int:
        from sqlalchemy import func as sa_func
        highest = (
            db.query(sa_func.max(HarnessEvent.seq))
            .filter(HarnessEvent.session_id == session_id)
            .scalar()
        )
        return 0 if highest is None else int(highest) + 1


def _to_event(row: HarnessEvent) -> SessionEvent:
    try:
        data = json.loads(row.data)
    except (json.JSONDecodeError, TypeError):
        # A corrupt row must not take the whole trajectory down with it.
        logger.warning("[harness] unreadable event data at %s#%s", row.session_id, row.seq)
        data = {}
    return SessionEvent(type=row.type, seq=row.seq, time=row.time, data=data)

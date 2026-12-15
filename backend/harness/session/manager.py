"""Session lifecycle: create, list, fork, delete, and the workspace behind each.

The event log is immutable; this module owns the mutable header row that points
at it — ownership, title, status — plus the workspace directory on disk.
"""
import logging
import shutil
import uuid

from sqlalchemy import func, or_, select

from core.database import SessionLocal
from core.errors import NotFoundError, PermissionError_, ValidationError
from harness import events as ev
from harness.llm import pricing
from harness.sandbox.workspace import Workspace
from harness.session.sqlite_store import SqliteSessionStore
from models.harness import HarnessEvent, HarnessSession

logger = logging.getLogger(__name__)

DEFAULT_PAGE_SIZE = 30
MAX_PAGE_SIZE = 100


def mark_abandoned_turn(session_id: str) -> None:
    store = SqliteSessionStore()
    with SessionLocal() as db:
        marker = store._turn_marker(db, session_id)
        if not marker or marker.type not in (ev.TURN_START, ev.TOOL_APPROVAL_DECISION):
            return
        runner_seq = marker.seq
    store.append_many(session_id, [(ev.TURN_END, {
        "outcome": "error", "reason": ev.ABANDONED_TURN,
    })], runner_seq=runner_seq)


def create(user_id: int, preset: str, title: str = "", *, runtime=None) -> HarnessSession:
    session_id = uuid.uuid4().hex
    if runtime and runtime.project:
        Workspace(session_id, runtime).ensure()
    with SessionLocal() as db:
        row = HarnessSession(id=session_id, user_id=user_id, preset=preset, title=title)
        db.add(row)
        db.commit()
        db.refresh(row)
        db.expunge(row)

    Workspace(session_id, runtime).ensure()
    data = {"preset": preset, "format_version": ev.SESSION_FORMAT_VERSION}
    if runtime is not None:
        data["runtime"] = runtime.snapshot()
    SqliteSessionStore().append(session_id, ev.SESSION_START, data)
    return row


def create_subagent(parent_id: str, agent: str, task: str) -> HarnessSession:
    """A child session for one delegated run.

    No workspace is created: a subagent shares its parent's directory, because a
    task like "fix these three files" is meaningless against an empty one.
    """
    with SessionLocal() as db:
        parent = db.get(HarnessSession, parent_id)
        if parent is None:
            raise NotFoundError("父会话不存在")
        session_id = uuid.uuid4().hex
        row = HarnessSession(
            id=session_id,
            user_id=parent.user_id,
            preset=parent.preset,
            title=f"[{agent}] {task}"[:200],
            parent_id=parent_id,
            agent=agent,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        db.expunge(row)

    SqliteSessionStore().append(
        session_id, ev.SESSION_START,
        {"agent": agent, "parent_id": parent_id, "format_version": ev.SESSION_FORMAT_VERSION},
    )
    return row


def count_children(session_id: str) -> int:
    with SessionLocal() as db:
        return db.scalar(
            select(func.count()).select_from(HarnessSession)
            .where(HarnessSession.parent_id == session_id)
        ) or 0


def child_sessions(session_id: str, user_id: int) -> list[HarnessSession]:
    """Subagent runs dispatched by this session, oldest first."""
    get_owned(session_id, user_id)
    with SessionLocal() as db:
        rows = db.scalars(
            select(HarnessSession)
            .where(HarnessSession.parent_id == session_id)
            .order_by(HarnessSession.created_at)
        ).all()
        for row in rows:
            db.expunge(row)
    return rows


def get_owned(session_id: str, user_id: int) -> HarnessSession:
    """The session, or an error. Ownership is checked here so routers cannot forget."""
    with SessionLocal() as db:
        row = db.get(HarnessSession, session_id)
        if row is None:
            raise NotFoundError("会话不存在")
        if row.user_id != user_id:
            raise PermissionError_("无权访问该会话")
        db.expunge(row)
    return row


def list_for_user(user_id: int, query: str = "", page: int = 1, page_size: int = 0) -> tuple:
    """`(total, rows)` for one user, newest first, optionally filtered."""
    page = max(1, page)
    page_size = min(page_size or DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE)

    with SessionLocal() as db:
        # Subagent runs are reachable from their parent's trajectory, not from
        # the sidebar — a single delegating turn could otherwise bury a day of
        # real sessions.
        stmt = select(HarnessSession).where(
            HarnessSession.user_id == user_id, HarnessSession.parent_id.is_(None)
        )
        if query.strip():
            like = f"%{query.strip()}%"
            # Search titles and what the user actually typed. Assistant text and
            # tool output are excluded on purpose: they are long, and matching
            # them makes every session look relevant.
            matching_ids = (
                select(HarnessEvent.session_id)
                .where(HarnessEvent.type == ev.USER_MESSAGE, HarnessEvent.data.like(like))
                .scalar_subquery()
            )
            stmt = stmt.where(or_(
                HarnessSession.title.like(like),
                HarnessSession.id.in_(matching_ids),
            ))

        total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = db.scalars(
            stmt.order_by(HarnessSession.updated_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        for row in rows:
            db.expunge(row)
    return total, rows


def delete(session_id: str, user_id: int) -> None:
    get_owned(session_id, user_id)
    history = SqliteSessionStore().read(session_id)
    project = any(e.type == ev.SESSION_START and e.data.get("runtime", {}).get("root") for e in history)
    with SessionLocal() as db:
        for child in db.scalars(
            select(HarnessSession).where(HarnessSession.parent_id == session_id)
        ).all():
            db.delete(child)      # shares the parent's workspace, so nothing on disk
        row = db.get(HarnessSession, session_id)
        if row is not None:
            db.delete(row)        # events cascade
            db.commit()
    if not project:
        Workspace(session_id).destroy()


def fork(session_id: str, user_id: int, seq: int) -> HarnessSession:
    """Branch a new session off `session_id`, carrying history up to `seq`.

    The workspace is copied too — a trajectory without the files it produced
    would replay into a different world than the one it ran in.
    """
    origin = get_owned(session_id, user_id)
    store = SqliteSessionStore()
    history = [e for e in store.read(session_id) if e.seq <= seq]
    if not history:
        raise ValidationError("该位置之前没有可复制的历史")

    new_id = uuid.uuid4().hex
    with SessionLocal() as db:
        db.add(HarnessSession(
            id=new_id,
            user_id=user_id,
            preset=origin.preset,
            title=(origin.title or "会话") + "（分支）",
            forked_from=session_id,
            forked_at_seq=seq,
        ))
        db.add_all([
            HarnessEvent(
                session_id=new_id, seq=e.seq, type=e.type, time=e.time,
                data=_dump(e.data),
            )
            for e in history
        ])
        db.commit()

    # Marks where inherited history stops and new work begins.
    store.append(new_id, ev.SESSION_END_SEED, {"forked_from": session_id, "at_seq": seq})

    if any(e.type == ev.SESSION_START and e.data.get("runtime", {}).get("root") for e in history):
        # A project fork branches the log only. Both sessions see the same files.
        return get_owned(new_id, user_id)
    source = Workspace(session_id)
    target = Workspace(new_id)
    try:
        shutil.copytree(source.root, target.ensure(), dirs_exist_ok=True)
    except OSError as e:
        logger.warning("[harness] workspace copy failed for fork %s: %s", new_id, e)

    return get_owned(new_id, user_id)


def set_title(session_id: str, title: str) -> None:
    _update(session_id, title=title[:200])


def touch(session_id: str) -> None:
    """Bump `updated_at` so the sidebar ordering follows activity."""
    _update(session_id)


def usage_summary(session_id: str) -> dict:
    """Token and cost totals for a session *and every subagent it dispatched*.

    Children are included because their tokens are billed the same as anyone
    else's: a readout that quietly omitted them would understate a delegating
    session by most of its actual cost.
    """
    store = SqliteSessionStore()
    with SessionLocal() as db:
        child_ids = list(db.scalars(
            select(HarnessSession.id).where(HarnessSession.parent_id == session_id)
        ).all())

    usage = []
    main = children = local = dedicated = shared = 0
    for sid in [session_id] + child_ids:
        for event in store.read(sid):
            if event.type == ev.LLM_USAGE:
                usage.append(event.data)
                if sid == session_id:
                    main += 1
                else:
                    children += 1
            elif event.type == ev.TOOL_AUTO_REVIEW:
                route = event.data.get("review_route")
                local += route == "local"
                shared += route == "main"
                dedicated += route == "dedicated"
    return {**pricing.summarize(usage), "main_requests": main, "subagent_requests": children,
            "review_requests": shared + dedicated, "dedicated_reviews": dedicated,
            "main_reviews": shared, "local_reviews": local}


def _update(session_id: str, **fields) -> None:
    with SessionLocal() as db:
        row = db.get(HarnessSession, session_id)
        if row is None:
            return
        for key, value in fields.items():
            setattr(row, key, value)
        # An UPDATE with no changed column still fires onupdate for updated_at.
        row.updated_at = func.now()
        db.commit()


def _dump(data: dict) -> str:
    import json
    return json.dumps(data, ensure_ascii=False, default=str)

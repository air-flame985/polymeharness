"""Context compaction.

When a session outgrows its budget, the oldest stretch is replaced by a summary
so the run can continue. The original events are never removed — the log stays
append-only, and `derive_messages()` simply stops projecting the covered range.
"""
import logging
from pathlib import Path

from harness import events as ev
from harness.events import SessionEvent
from harness.session.projection import _latest_compaction, compaction_boundary, derive_messages, estimate_tokens

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).resolve().parent.parent / "data" / "prompts" / "compaction.md"

# Below this, a summary is not worth the request that produces it. It also
# stops a pathological loop: every request carries an irreducible floor (the
# system prompt plus the tool schemas, well over a thousand tokens) that no
# amount of compacting can remove, so a budget set near or below that floor
# would otherwise summarise on every single step and never come under it.
MIN_COMPACTION_GAIN_TOKENS = 500
# Includes headroom for a thinking model's reasoning tokens, which are spent
# before any summary text appears. See TITLE_MAX_TOKENS.
SUMMARY_MAX_TOKENS = 3000


def _measured_prompt_tokens(log: list[SessionEvent]) -> int | None:
    """The provider's own count for the last request, if it is still valid.

    Far better than any heuristic: `estimate_tokens` sees only message text,
    while a real request also carries the system prompt and — much larger — the
    tool schemas, which together ran to thousands of tokens the estimate never
    counted. A session measured at 9,874 prompt tokens estimated at 426.

    Returns None when there is no usable measurement: either none yet, or the
    newest one predates a compaction and so describes a context that no longer
    exists. Compacting on a stale figure would compact again and again without
    ever seeing the effect.
    """
    usage_seq, usage_tokens, compaction_seq = -1, None, -1
    for e in log:
        if e.type == ev.LLM_USAGE:
            usage_seq, usage_tokens = e.seq, e.data.get("prompt_tokens")
        elif e.type == ev.COMPACTION_SUMMARY:
            compaction_seq = e.seq
    if usage_tokens is None or usage_seq < compaction_seq:
        return None
    if not usage_tokens:
        return None
    added = []
    completion = 0
    for event in reversed(log):
        if event.seq <= usage_seq:
            completion = event.data.get("completion_tokens", 0)
            break
        if event.type in (ev.USER_MESSAGE, ev.SYSTEM_NOTIFICATION, ev.TOOL_RESULT):
            parts = [{"type": "text", "text": str(event.data.get("content", ""))}]
            for ref in event.data.get("attachments") or ():
                if isinstance(ref, dict) and str(ref.get("media_type") or "").startswith("image/"):
                    parts.append({"type": "image_url"})
            obs = event.data.get("file_observation") or {}
            if isinstance(obs, dict) and str(obs.get("media_type") or "").startswith("image/"):
                parts.append({"type": "image_url"})
            added.append({"content": parts})
    return int(usage_tokens) + estimate_tokens(added) + int(completion or 0)


def step_cut(log, covered, keep=4):
    """Only cut before a later step, after all preceding calls settled."""
    start = next((index for index in range(len(log)-1, -1, -1)
                  if log[index].type == ev.TURN_START), None)
    if not start or log[start-1].type not in (ev.USER_MESSAGE, ev.SYSTEM_NOTIFICATION):
        return -1, []
    steps = [event.seq for event in log[start:] if event.type == ev.STEP_START and event.seq > covered]
    if len(steps) <= keep:
        return -1, []
    boundary = steps[-keep] - 1
    pending = set()
    pinned = [log[start-1].seq]
    for event in log[start+1:]:
        if event.seq > boundary:
            break
        if event.type == ev.USER_MESSAGE:
            pinned.append(event.seq)
        if event.seq <= covered:
            continue
        if event.type == ev.ASSISTANT_MESSAGE:
            if pending:
                return -1, []
            pending.update(call["id"] for call in event.data.get("tool_calls") or [])
        elif event.type == ev.TOOL_RESULT:
            pending.discard(event.data.get("tool_call_id"))
    return (-1, []) if pending else (boundary, pinned)


async def maybe_compact(hctx, log: list[SessionEvent], budget_tokens: int) -> list[SessionEvent]:
    """Compact if over budget. Returns the log to project from."""
    used = _measured_prompt_tokens(log)
    if used is None:
        # No measurement to go on (first request of a session, or one already
        # taken before the last compaction) — fall back to the estimate.
        used = estimate_tokens(derive_messages(log, hctx.system_prompt))
    if used <= budget_tokens:
        return log

    _, covered = _latest_compaction(log)
    boundary = compaction_boundary(log)
    pinned = []
    gain = _compactable_tokens(log, hctx.system_prompt, boundary) if boundary > covered else 0
    if gain < MIN_COMPACTION_GAIN_TOKENS:
        boundary, pinned = step_cut(log, covered)
        if boundary <= covered:
            return log
        gain = _compactable_tokens(log, hctx.system_prompt, boundary, pinned)
    if gain < MIN_COMPACTION_GAIN_TOKENS:
        logger.warning(
            "[harness] %s 超出预算 %s（当前 %s），但可压缩的历史只有约 %s tokens。"
            "请求的固定开销（系统提示词 + 工具 schema）本身就接近预算，"
            "请调高 HARNESS_CONTEXT_BUDGET_TOKENS。",
            hctx.session_id, budget_tokens, used, gain,
        )
        return log

    summary = await _summarize(hctx, log, boundary)
    if not summary:
        return log

    hctx.emit(ev.COMPACTION_SUMMARY, {
        "covers_to_seq": boundary,
        "summary": summary,
        "pinned_inputs": pinned,
    })
    logger.info("[harness] compacted %s up to seq %s (was %s tokens, budget %s)",
                hctx.session_id, boundary, used, budget_tokens)
    return hctx.view.sync()


async def _summarize(hctx, log: list[SessionEvent], boundary: int) -> str:
    try:
        instruction = PROMPT_FILE.read_text(encoding="utf-8").strip()
    except OSError as e:
        logger.error("[harness] compaction prompt unreadable: %s", e)
        return ""

    transcript = _render(log, boundary)
    if not transcript:
        return ""

    try:
        result = await hctx.llm.complete(
            [{"role": "user", "content": f"{instruction}\n\n---\n\n{transcript}"}],
            max_tokens=SUMMARY_MAX_TOKENS,
        )
    except Exception as e:
        # Compaction is best-effort: a failed summary must not kill the turn.
        logger.warning("[harness] compaction failed: %s", e)
        return ""
    return result.content.strip()


def _compactable_tokens(log: list[SessionEvent], system_prompt: str, boundary: int, pinned=()) -> int:
    """Roughly how much a compaction at `boundary` would remove.

    The difference between projecting the whole log and projecting only what
    survives the cut — i.e. the part compaction can actually reach, which
    excludes the system prompt and the tool schemas.
    """
    before = estimate_tokens(derive_messages(log, system_prompt))
    after = estimate_tokens(derive_messages([e for e in log if e.seq > boundary or e.seq in pinned or e.type == ev.COMPACTION_SUMMARY], system_prompt))
    return max(0, before - after)


def _render(log: list[SessionEvent], boundary: int) -> str:
    prior, covered = _latest_compaction(log)
    lines = [f"[之前的摘要] {prior}"] if prior else []
    for e in log:
        if e.seq <= covered:
            continue
        if e.seq > boundary:
            break
        if e.type == ev.USER_MESSAGE:
            lines.append(f"[用户] {e.data.get('content', '')}")
            for ref in e.data.get("attachments", []):
                lines.append(f"[用户图片，保留路径供 view_image 查看] {ref['path']}")
        elif e.type == ev.SYSTEM_NOTIFICATION:
            lines.append(f"[后台通知，非用户指令] {e.data.get('content', '')}")
        elif e.type == ev.ASSISTANT_MESSAGE:
            text = e.data.get("content", "")
            if text:
                lines.append(f"[助手] {text}")
            for call in e.data.get("tool_calls") or []:
                fn = call.get("function", {})
                lines.append(f"[调用] {fn.get('name', '')} {fn.get('arguments', '')[:300]}")
        elif e.type == ev.TOOL_RESULT:
            lines.append(f"[结果] {str(e.data.get('content', ''))[:500]}")
            for ref in e.data.get("attachments", []):
                if isinstance(ref, dict) and ref.get("path"):
                    lines.append(f"[工具观察图片] {ref['path']}")
        elif e.type == ev.TURN_END and e.data.get("reason") == ev.ABANDONED_TURN:
            lines.append("[回合中止] 没有已提交结果的调用状态未知，重试前需核对实际状态。")
    return "\n".join(lines)

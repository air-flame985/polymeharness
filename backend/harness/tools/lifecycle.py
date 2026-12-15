"""One durable outer call and result across the unified tool lifecycle."""
from dataclasses import dataclass, replace
from functools import partial
import json

from core.config import get_settings
from core.errors import AppError, ValidationError
from harness import events as ev
from harness.attachments import AttachmentStore, BinaryContent
from harness.loop import interrupt
from harness.loop.hooks import PRE_EXECUTE
from harness.mcp.desktop_guard import DesktopToolGuard, is_sensitive_desktop_action as _is_sensitive_desktop_action
from harness.session.projection import derive_messages, find_visible_read
from harness.tools.approval import ALLOW, ASK
from harness.tools.auto_review import (
    POLICY_VERSION, auto_review_enabled, current_user_message, prepare_action, review_call,
)
from harness.tools.base import ToolContext, ToolResult, ToolSpec
from harness.tools.grants import match_session_grant, suggest_grant_rule
from harness.tools.registry import parse_arguments
from harness.tools.safety_policy import local_policy

INTERRUPTED_RESULT = "用户中断了这次工具调用。"

_DEFAULT_GUARDS = (DesktopToolGuard(),)


@dataclass(frozen=True)
class ApprovalRequest:
    data: dict


def model_input(hctx, log):
    ctx = hctx.tool_context
    tools = hctx.tools.schemas()
    return derive_messages(log, hctx.system_prompt, load_image=AttachmentStore(ctx.workspace).load), tools


@dataclass
class Invocation:
    hctx: object
    spec: ToolSpec
    call_id: str
    seq: int
    log: list
    approved: dict | None = None
    decision: dict | None = None

    def _guard(self):
        finder = getattr(self.hctx.tools, "guard_for", None)
        if finder is not None:
            guard = finder(self.spec)
            if guard is not None:
                return guard
        for guard in _DEFAULT_GUARDS:
            if guard.matches(self.spec):
                return guard
        return None

    def request(self, raw, reason, **extra):
        args = parse_arguments(raw)
        guard = self._guard()
        if guard is not None:
            extra.update(guard.approval_extra(self.spec, args, self.log))
        if (
            getattr(self.hctx.tool_context.sandbox, "native", False) is True
            and self.spec.module == "shell"
            and "local_root" not in extra
        ):
            extra["local_root"] = self.hctx.tool_context.workspace.root
        if self.hctx.depth == 0 and "suggested_grant" not in extra:
            suggested = suggest_grant_rule(self.spec, args, self.hctx.tool_context.workspace)
            if suggested is not None:
                extra["suggested_grant"] = suggested
        return ApprovalRequest({
            "name": self.spec.name, "tool_call_id": self.call_id, "arguments": raw,
            "source": self.spec.source,
            "permission": self.spec.permission, "reason": reason, "tool_call_seq": self.seq, **extra,
        })

    async def authorize(self, raw, *, preauthorized=False, manual=None, audit=None):
        """Check every step, consuming a resumed approval only for its exact arguments."""
        hctx, spec = self.hctx, self.spec
        ctx = hctx.tool_context
        guard = self._guard()
        try:
            args = parse_arguments(raw)
            hard = None
            if getattr(ctx.sandbox, "native", False) is True:
                hard = local_policy(spec, args, ctx.workspace)
                if hard and hard.verdict == ASK and hctx.depth:
                    raise AppError("子代理不能批准本机操作")
            current = hctx.hooks.emit(PRE_EXECUTE, spec, args)
            if hard and hard.verdict not in (ALLOW, ASK):
                raise AppError(hard.reason)
            if hard and hard.verdict == ASK and current and current.verdict in (ALLOW, ASK):
                current = hard
                if not getattr(hard, "reviewable", False):
                    manual = {"reason": hard.reason, "fields": {"local_root": ctx.workspace.root}}
                if self.decision and self.decision["approved"] and self.approved.get("local_root") != ctx.workspace.root:
                    raise AppError("审批与当前本机目录不匹配，未执行")
            if current is None or current.verdict not in (ALLOW, ASK):
                raise AppError(current.reason if current else "工具审批策略未给出决定")
            guard_allow = None
            if guard is not None:
                guard_result = guard.preflight(spec, args, self.log, self.decision)
                if guard_result is not None:
                    if "allow_audit" in guard_result:
                        guard_allow = guard_result["allow_audit"]
                    else:
                        manual = guard_result
            if self.decision is not None:
                approved, decision = self.approved, self.decision
                self.approved = self.decision = None
                if not decision["approved"]:
                    yield ToolResult("用户拒绝了这次工具调用。", True, denied=True)
                    return
                if approved["arguments"] != raw:
                    raise AppError("待执行参数与批准的参数不一致")
                if guard is not None:
                    ctx = guard.prepare_context(ctx, spec, decision)
            elif guard_allow is not None:
                yield hctx.emit(ev.TOOL_AUTO_REVIEW, {
                    "tool_call_seq": self.seq,
                    "user_message_seq": None,
                    "policy_version": POLICY_VERSION,
                    **guard_allow,
                    **(audit or {}),
                })
            elif (
                hctx.depth == 0
                and (manual or (current.verdict == ASK and not preauthorized))
                and (matched_rule := match_session_grant(self.log, spec, args, ctx.workspace)) is not None
            ):
                yield hctx.emit(ev.TOOL_AUTO_REVIEW, {
                    "tool_call_seq": self.seq,
                    "user_message_seq": None,
                    "verdict": "allow",
                    "model_verdict": None,
                    "review_status": "session_grant",
                    "action_facts": {
                        "tool": spec.name,
                        "source": spec.source,
                        "grant_kind": matched_rule["kind"],
                    },
                    "reason": f"命中本会话已批准规则：{matched_rule.get('label', matched_rule['kind'])}",
                    "review_model": "",
                    "review_route": "local",
                    "policy_version": POLICY_VERSION,
                    **(audit or {}),
                })
            elif manual:
                yield self.request(raw, manual["reason"], **manual["fields"])
                return
            elif current.verdict == ASK and not preauthorized:
                reason = current.reason
                permitted = False
                if hctx.depth == 0 and auto_review_enabled(self.log):
                    user = current_user_message(self.log)
                    fast_audit = (
                        guard.fast_allow_audit(spec, args, self.log, user, self.seq, POLICY_VERSION, audit)
                        if guard is not None
                        else None
                    )
                    if fast_audit is not None:
                        yield hctx.emit(ev.TOOL_AUTO_REVIEW, fast_audit)
                        permitted = True
                    else:
                        action = await prepare_action(spec, args, hctx.workspace, ctx)
                        # Visual reviews stay with the main endpoint; text-only reviews can use dedicated reviewer.
                        reviewer = hctx.reviewer if not action.image else None
                        model = reviewer or hctx.llm
                        options = {"timeout": get_settings().harness_reviewer_timeout_seconds} if reviewer else {}
                        review = await interrupt.wait(hctx.session_id, review_call(model, user, action, **options))
                        local = (
                            review.review_status == "missing_intent"
                            or (review.review_status == "manual_required" and review.model_verdict is None)
                        )
                        yield hctx.emit(ev.TOOL_AUTO_REVIEW, {
                            "tool_call_seq": self.seq, "user_message_seq": user.seq if user else None,
                            "verdict": review.verdict, "model_verdict": review.model_verdict,
                            "review_status": review.review_status, "action_facts": action.audit_facts(),
                            "reason": review.reason, "review_model": "" if local else getattr(model, "model", ""),
                            "review_route": "local" if local else ("dedicated" if reviewer else "main"),
                            "policy_version": POLICY_VERSION, **(audit or {}),
                        })
                        if review.verdict == "block":
                            raise AppError("自动审查拦截了这次调用，未执行。请向用户说明并等待进一步指示。")
                        if review.verdict == "allow":
                            check = hctx.hooks.emit(PRE_EXECUTE, spec, args)
                            if check is None or check.verdict not in (ALLOW, ASK):
                                raise AppError("自动审查后工具已不符合当前审批策略")
                            ctx = replace(ctx, reviewed_file=action.file)
                            permitted = True
                        else:
                            reason = "自动审查未能放行，需人工确认"
                if not permitted and not interrupt.is_set(hctx.session_id):
                    yield self.request(raw, reason)
                    return
            if interrupt.is_set(hctx.session_id):
                yield ToolResult(INTERRUPTED_RESULT, True, stops_turn=True)
                return
        except interrupt.Interrupted:
            yield ToolResult(INTERRUPTED_RESULT, True, stops_turn=True)
            return
        except AppError as error:
            yield ToolResult(f"错误：{error.message}", True)
            return
        yield ctx


async def _execute_invocation(inv, raw):
    async for item in inv.authorize(raw):
        if isinstance(item, ToolContext):
            if inv.spec.module == "fs" and inv.spec.name == "read":
                def can_view_image(path):
                    if "view_image" not in inv.hctx.tools:
                        return False
                    spec = inv.hctx.tools.get("view_image")
                    decision = inv.hctx.hooks.emit(PRE_EXECUTE, spec, {"path": path})
                    return decision is not None and decision.verdict == ALLOW

                item = replace(
                    item,
                    find_prior_read=partial(find_visible_read, inv.log),
                    can_view_image=can_view_image,
                )
            operation = inv.hctx.tools.execute_result(inv.spec.name, raw, item)
            if inv.spec.module in ("shell", "web") or inv.spec.source != "builtin":
                try:
                    yield await interrupt.wait(item.session_id, operation)
                except interrupt.Interrupted:
                    yield ToolResult(INTERRUPTED_RESULT, True, stops_turn=True)
            else:
                yield await operation
        else:
            yield item


def _persist_tool_images(hctx, tool_name: str, images: tuple) -> tuple[list[dict], str]:
    if not images:
        return [], ""
    store = AttachmentStore(hctx.workspace)
    refs: list[dict] = []
    notes: list[str] = []
    for item in images:
        if isinstance(item, BinaryContent):
            try:
                refs.append(store.save_tool_image(item.data, label=tool_name))
            except (ValidationError, OSError) as exc:
                msg = getattr(exc, "message", str(exc))
                notes.append(f"[附加观察图片未能保存：{msg}]")
        elif isinstance(item, dict) and item.get("path") and item.get("sha256"):
            refs.append(item)
    return refs, "\n".join(notes)


def _commit(hctx, name, call_id, result, spec):
    content = result.content
    saved_images, note = _persist_tool_images(hctx, name, result.images)
    if note:
        content = f"{content}\n{note}".strip()
    data = {
        "tool_call_id": call_id,
        "name": name,
        "content": content,
        "is_error": result.is_error,
        "stops_turn": result.stops_turn or bool(spec and spec.stops_turn and not result.is_error),
    }
    if saved_images:
        data["attachments"] = saved_images
    if result.execution is not None:
        data["execution"] = result.execution
    if result.file_observation is not None:
        data["file_observation"] = result.file_observation
    if result.denied:
        data["denied"] = True
    if result.events:
        return hctx.emit_many([*result.events, (ev.TOOL_RESULT, data)])[-1]
    return hctx.emit(ev.TOOL_RESULT, data)


def _argument_key(raw):
    try:
        return json.dumps(json.loads(raw), sort_keys=True, ensure_ascii=False)
    except (ValueError, TypeError):
        return raw


def _recent_failures(log, name):
    """Pair each consecutive failed result with its call, even across approval resumes."""
    pending = None
    failures = []
    for event in reversed(log):
        if event.type in (ev.TURN_START, ev.USER_MESSAGE, ev.USER_STEER, ev.TURN_END):
            break
        if event.type == ev.TOOL_RESULT:
            if event.data.get("name") != name or not event.data.get("is_error"):
                break
            pending = event.data
        elif event.type == ev.TOOL_CALL and pending is not None:
            if event.data.get("tool_call_id") != pending.get("tool_call_id"):
                break
            failures.append(_argument_key(event.data.get("arguments", "{}")))
            pending = None
            if len(failures) == 2:
                break
    return failures


async def _dispatch(hctx, data, seq, log, decision=None):
    name, call_id = data["name"], data["tool_call_id"]
    failures = _recent_failures(log, name)
    if decision is None and failures and _argument_key(data["arguments"]) in failures:
        result = ToolResult("已停止：相同参数的调用已失败，本次未重复执行。请检查参数后再试。", True, stops_turn=True)
        yield _commit(hctx, name, call_id, result, None)
        return
    source = data.get("source", "")
    if decision and decision.get("approved") and source.startswith("mcp:") and name not in hctx.tools:
        await hctx.tools.discover(hctx.tool_context, source[4:])
    if decision and source and name in hctx.tools and hctx.tools.get(name).source != source:
        yield _commit(hctx, name, call_id, ToolResult("工具来源已改变，审批失效", True, stops_turn=True), None)
        return
    if name not in hctx.tools:
        reason = f"错误：本次会话没有启用工具 {name}"
        if name.startswith("desktop_") and any(
            item.get("deferred") and item.get("name") == "desktop" for item in hctx.tools.mcp_status()
        ):
            reason = '桌面工具尚未加载，请先调用 mcp_discover(server="desktop")，再申请本轮应用授权。'
        yield _commit(hctx, name, call_id, ToolResult(reason, True, stops_turn=len(failures) >= 2), None)
        return
    spec = hctx.tools.get(name)
    inv = Invocation(hctx, spec, call_id, seq, log, data if decision else None, decision)
    async for item in _execute_invocation(inv, data["arguments"]):
        if isinstance(item, ToolResult):
            if len(failures) >= 2 and item.is_error and not item.stops_turn and item.content != INTERRUPTED_RESULT:
                item = replace(item, stops_turn=True, content="同一工具连续失败 3 次，已停止本轮。" + item.content)
            yield _commit(hctx, name, call_id, item, spec)
            if item.content == INTERRUPTED_RESULT:
                yield hctx.emit(ev.AGENT_INTERRUPT, {"where": "tool"})
            return
        yield item
        if isinstance(item, ApprovalRequest):
            return


async def run_call(hctx, call, log):
    fn = call.get("function", {})
    data = {"tool_call_id": call.get("id", ""), "name": fn.get("name", ""),
            "arguments": fn.get("arguments", "") or "{}"}
    if data["name"] == "bash" and "bash" in hctx.tools:
        data["shell_backend"] = hctx.runtime.shell or "Restricted"
    requested = hctx.emit(ev.TOOL_CALL, data)
    yield requested
    async for item in _dispatch(hctx, data, requested.seq, log):
        yield item


async def resume_call(hctx, data, decision):
    log = hctx.view.sync()
    async for item in _dispatch(hctx, data, data.get("tool_call_seq", -1), log, decision):
        yield item

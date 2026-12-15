"""Opt-in Windows Calculator smoke with scripted model and temporary SQLite.

Run with --launch. Only approves the official calculator and the fixed sequence
of semantic button presses below. Never sends pixels, keystrokes or network calls.
"""
import argparse
import asyncio
from contextlib import closing
import json

APP = "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"
KEYS = "100+1000="
LABELS = {"1": ("一", "One", "1"), "0": ("零", "Zero", "0"),
          "+": ("加", "Plus"), "=": ("等于", "Equals")}


def display(view):
    return next(n["name"] for n in view["nodes"].values()
                if n["role"] == "Text" and n["name"].startswith(("显示为", "Display is")))


async def exercise(driver, fixture):
    from harness import events as ev, run_turn, resume_turn
    from harness.llm.base import LLMDelta, LLMResult, LLMToolCall

    ctx, _ = fixture.Approvals().desktop_context()
    service = ctx.tool_context.desktop
    service.driver = driver
    ctx.max_steps = 16
    sequence = iter((KEYS[:4], KEYS[4:]))
    issued = []

    async def stream(messages, tools):
        def call(name, **args):
            if name not in {t["function"]["name"] for t in tools}:
                raise RuntimeError(f"{name} is not available")
            issued.append((name, args))
            return LLMDelta(result=LLMResult(tool_calls=[
                LLMToolCall(str(len(issued)), name, json.dumps(args, ensure_ascii=False))]))

        if not issued:
            yield call("desktop_request", application="Calculator", purpose="100+1000")
            return
        view = json.loads(messages[-1]["content"])
        if view.get("next") == "desktop_launch":
            yield call("desktop_launch")
        elif view.get("next") == "desktop_observe":
            yield call("desktop_observe", full=True)
        else:
            value = display(view)
            print(value, flush=True)
            if not view.get("controls_only") or view.get("pause"):
                raise RuntimeError("Unexpected desktop state")
            if issued[-1][0] in ("desktop_observe", "desktop_launch") and value not in ("显示为 0", "Display is 0"):
                raise RuntimeError("Expected an empty standard calculator")
            keys = next(sequence, None)
            if keys is None:
                if value.replace(",", "") not in ("显示为 1100", "Display is 1100"):
                    raise RuntimeError("Unexpected calculator result")
                yield LLMDelta(result=LLMResult(content=value))
                return
            actions = []
            for key in keys:
                refs = [ref for ref, n in view["nodes"].items() if n["role"] == "Button"
                        and n["name"] in LABELS[key] and "click" in n["actions"]]
                if len(refs) != 1:
                    raise RuntimeError(f"Expected one button for {key}")
                actions.append(dict(action="click", element=refs[0], delivery="background"))
            yield call("desktop_act", snapshot_id=view["snapshot_id"], actions=actions, observe_after="full")

    ctx.llm.stream = stream
    events = await fixture.collect(run_turn(ctx, "100+1000", approval_mode="auto"))
    approvals = 0
    while events[-1].type == ev.TOOL_APPROVAL:
        approval = events[-1]
        name, args = issued[-1]
        if name != approval.data["name"] or args != json.loads(approval.data["arguments"]):
            raise RuntimeError("Unexpected approval target")
        if name == "desktop_request":
            proposal = approval.data["desktop_proposal"]
            if proposal.get("app", {}).get("aumid") != APP or proposal.get("scope") != "window":
                raise RuntimeError("Close Windows Calculator before running this smoke")
        else:
            raise RuntimeError("Unexpected action")
        approvals += 1
        events = await fixture.collect(resume_turn(ctx, approval.seq, True))
    log = ctx.store.read(ctx.session_id)
    if (events[-1].type != ev.TURN_END or service.has_task(log) or approvals != 1
            or not any(e.type == ev.ASSISTANT_MESSAGE and e.data.get("content", "").replace(",", "")
                       in ("显示为 1100", "Display is 1100") for e in log)):
        raise RuntimeError([(e.type, str(e.data.get("content") or e.data.get("message"))[:140])
                            for e in log[-10:]])
    counts = fixture.manager.usage_summary(ctx.session_id)
    print("Scripted main / review:", counts["main_requests"], counts["review_requests"])
    if counts["batch_reviews"] != 2 or counts["review_requests"] != 2:
        raise RuntimeError("Expected one automatic review per batch")
    print("Verified launch, binding, UIA, display and grant expiry.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--launch", required=True, action="store_true")
    parser.parse_args()
    import test_approvals as fixture
    from harness.desktop.worker import DesktopWorker

    fixture.Approvals.setUpClass()
    try:
        with closing(DesktopWorker()) as worker:
            asyncio.run(exercise(worker, fixture))
    finally:
        fixture.tearDownModule()

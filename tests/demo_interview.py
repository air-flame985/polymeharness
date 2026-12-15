"""Run as a standalone process. Uses the offline approval test fixture."""
import asyncio
from test_approvals import Approvals, LLMResult, call, collect, resume_turn, ConflictError, engine


async def main():
    Approvals.setUpClass()
    case = Approvals()
    ctx = case.context(LLMResult(tool_calls=[call("demo")]), LLMResult(content="done"))
    pending = await case.pause(ctx)
    print("Scripted model | simulated write | temporary SQLite")
    print(f"Pending #{pending.seq} | executions = {case.executions}")
    await collect(resume_turn(ctx, pending.seq, True))
    for event in ctx.store.read(ctx.session_id):
        print(f"{event.seq:3}  {event.type}")
    print(f"Approved | executions = {case.executions}")
    try:
        await collect(resume_turn(ctx, pending.seq, True))
    except ConflictError:
        print(f"Duplicate rejected | executions = {case.executions}")
    else:
        raise AssertionError("Duplicate approval accepted")
    case.assertEqual(case.executions, 1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        engine.dispose()

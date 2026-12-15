"""Shell tool handler. Registration is gated by HARNESS_SHELL_ENABLED."""
from harness.tools.base import ToolContext, ToolResult


async def bash(ctx: ToolContext, command: str, timeout: int = 0):
    result = await ctx.sandbox.run(command, timeout=timeout)
    if getattr(ctx.sandbox, "native", False):
        return ToolResult(f"退出码 {result.exit_code}\n{result.render()}",
                          is_error=result.timed_out or result.exit_code != 0, stops_turn=result.timed_out,
                          execution={"exit_code": result.exit_code, "timed_out": result.timed_out,
                                     "truncated": result.truncated})
    return result.render()


HANDLERS = {"bash": bash}

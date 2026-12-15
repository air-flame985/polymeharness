"""What a tool is: a data-defined contract bound to a code handler."""
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from harness.sandbox.workspace import ReviewedFile

# Permission classes. They drive the approval policy and nothing else, so a new
# class only needs a rule in `harness/tools/approval.py`.
PERMISSION_READ = "read"
PERMISSION_WRITE = "write"
PERMISSION_EXEC = "exec"
PERMISSIONS = (PERMISSION_READ, PERMISSION_WRITE, PERMISSION_EXEC)


@dataclass(frozen=True)
class ToolAnnotations:
    """Behavioral hints aligned with the Model Context Protocol specification."""

    title: str = ""
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False


@dataclass
class ToolContext:
    """What a handler is allowed to reach.

    Handlers get this instead of module-level globals so a tool can be exercised
    against a throwaway workspace without a running server.
    """

    session_id: str
    sandbox: Any                       # harness.sandbox.base.Sandbox
    workspace: Any                     # harness.sandbox.workspace.Workspace
    skills: list[str] | None = None    # skills load_skill may read; None means all
    # Session-local emitter. Completion events are committed with ToolResult.
    emit: Any = None                   # Callable[[str, dict], SessionEvent] | None
    depth: int = 0                     # 0 for a user's session, 1 inside a subagent
    jobs: Any = None                   # Session-scoped background subagent registry (REPL)
    find_prior_read: Callable[[dict], int | None] | None = None
    can_view_image: Callable[[str], bool] | None = None
    delegated_tools: frozenset[str] | None = None
    approval_terminal: tuple[int, int] | None = None
    reviewed_file: "ReviewedFile | None" = None


@dataclass(frozen=True)
class ToolResult:
    content: str
    is_error: bool = False
    file_observation: dict | None = None
    images: tuple[Any, ...] = ()       # BinaryContent or attachment reference dicts
    stops_turn: bool = False
    events: tuple[tuple[str, dict], ...] = ()
    denied: bool = False
    execution: dict | None = None


@dataclass(frozen=True)
class ToolSpec:
    """One tool: its model-facing contract plus the function that runs it."""

    name: str
    description: str
    parameters: dict                   # JSON Schema, from builtin JSON or MCP server
    permission: str
    handler: Callable[..., Awaitable[str | ToolResult]]
    module: str = ""                   # builtin module name or MCP server namespace
    source: str = "builtin"            # 'builtin', 'mcp:<server>', or 'plugin:<name>'
    stops_turn: bool = False           # ends the turn after this call (exit_plan_mode, corpus_answer)
    annotations: ToolAnnotations = field(default_factory=ToolAnnotations)
    validate_signature: bool = True    # True for Python builtins; False uses JSON Schema validation
    summarize_action: Callable[[dict], dict] | None = None

    def to_wire(self) -> dict:
        """The entry the provider sees in the request's `tools` array."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def describe(self) -> dict:
        """Plain description for UI / CLI inspection."""
        return {
            "name": self.name,
            "description": self.description,
            "permission": self.permission,
            "module": self.module,
            "source": self.source,
            "stops_turn": self.stops_turn,
            "annotations": {
                "title": self.annotations.title,
                "read_only": self.annotations.read_only,
                "destructive": self.annotations.destructive,
                "idempotent": self.annotations.idempotent,
                "open_world": self.annotations.open_world,
            },
        }

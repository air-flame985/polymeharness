"""The tool registry: aggregates builtin and MCP ToolProviders, and guards execution.

Builtin contracts come from `harness/data/tools/*.json`; handlers come from the
modules in `harness/tools/builtin/`. External capabilities (including the
standalone Desktop Computer Use server and third-party MCP servers) join through
the exact same `ToolProvider` interface without modifying the core harness.
"""
from __future__ import annotations

from dataclasses import replace
import asyncio
import inspect
import json
import logging
from functools import lru_cache
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol

from core.config import get_settings
from core.errors import AppError, NotFoundError, ValidationError
from harness.tools.base import PERMISSIONS, PERMISSION_READ, ToolAnnotations, ToolContext, ToolResult, ToolSpec
from harness.tools.schema import validate_schema_arguments

settings = get_settings()
logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
TOOLS_DIR = DATA_DIR / "tools"
PROMPTS_DIR = DATA_DIR / "prompts"
PRESETS_DIR = DATA_DIR / "presets"
BUILTIN_DIR = Path(__file__).resolve().parent / "builtin"

# Modules a deployment can switch off wholesale, and the setting that decides.
_MODULE_GATES = {
    "shell": "harness_shell_enabled",
    "subagent": "harness_subagent_enabled",
    "corpus": "harness_corpus_enabled",
}

# Loader-internal key: where this definition's system prompt file lives.
PROMPT_DIR_KEY = "_prompt_dir"


class ToolProvider(Protocol):
    """Uniform capability source for builtin modules, plugins, and MCP servers."""

    name: str

    def specs(self, runtime=None) -> list[ToolSpec]: ...
    def close(self) -> None: ...


def _discover() -> list[tuple[str, ModuleType]]:
    """Every `(module_name, module)` builtin pair in deterministic sorted order."""
    found: list[tuple[str, ModuleType]] = []
    for path in sorted(TOOLS_DIR.glob("*.json")):
        name = path.stem
        if name.startswith("_"):
            continue
        try:
            found.append((name, import_module(f"harness.tools.builtin.{name}")))
        except ImportError as e:
            raise ValidationError(
                f"工具契约 {path.name} 没有对应实现 harness/tools/builtin/{name}.py：{e}"
            )

    _warn_about_orphan_modules({name for name, _ in found})
    return found


def _warn_about_orphan_modules(declared: set[str]) -> None:
    for path in sorted(BUILTIN_DIR.glob("*.py")):
        if path.stem.startswith("_") or path.stem in declared:
            continue
        logger.info(
            "[harness] %s has no contract in data/tools/%s.json and is not loaded",
            path.name, path.stem,
        )


@lru_cache()
def load_specs() -> dict[str, ToolSpec]:
    """Every builtin tool the build knows about, bound and validated."""
    specs: dict[str, ToolSpec] = {}

    for module_name, module in _discover():
        contract_file = TOOLS_DIR / f"{module_name}.json"
        try:
            with open(contract_file, "r", encoding="utf-8") as f:
                contracts = json.load(f).get("tools", [])
        except (OSError, json.JSONDecodeError) as e:
            raise ValidationError(f"工具契约文件无法读取（{contract_file.name}）：{e}")

        handlers = getattr(module, "HANDLERS", {})
        for contract in contracts:
            name = contract.get("name", "")
            handler = handlers.get(name)
            if handler is None:
                raise ValidationError(f"工具 {name!r} 在 {contract_file.name} 中声明，但没有对应实现")
            permission = contract.get("permission", "")
            if permission not in PERMISSIONS:
                raise ValidationError(f"工具 {name!r} 的 permission 非法：{permission!r}")

            raw_ann = contract.get("annotations") or {}
            annotations = ToolAnnotations(
                title=str(raw_ann.get("title") or ""),
                read_only=bool(raw_ann.get("readOnlyHint", permission == PERMISSION_READ)),
                destructive=bool(raw_ann.get("destructiveHint", False)),
                idempotent=bool(raw_ann.get("idempotentHint", False)),
                open_world=bool(raw_ann.get("openWorldHint", module_name == "web")),
            )

            specs[name] = ToolSpec(
                name=name,
                description=contract.get("description", ""),
                parameters=contract.get("parameters", {"type": "object", "properties": {}}),
                permission=permission,
                handler=handler,
                module=module_name,
                source="builtin",
                stops_turn=bool(contract.get("stops_turn", False)),
                annotations=annotations,
                validate_signature=True,
            )

    return specs


def expand_tools(names: list, available: dict[str, ToolSpec]) -> list[str]:
    """Resolve a definition's `tools` list, honouring `*`, `mcp:*`, and `module:*`."""
    out: list[str] = []
    seen: set[str] = set()

    def take(name: str) -> None:
        if name not in seen:
            seen.add(name)
            out.append(name)

    for entry in names:
        entry = str(entry)
        if entry == "*":
            for name in available:
                take(name)
        elif entry == "mcp:*":
            for name, spec in available.items():
                if spec.source.startswith("mcp:"):
                    take(name)
        elif entry.endswith(":*"):
            module = entry[:-2]
            matched = [
                n for n, s in available.items()
                if s.module == module or s.source == f"mcp:{module}" or s.source == module
            ]
            if not matched:
                logger.warning("[harness] no tools found for module wildcard %r", entry)
            for name in matched:
                take(name)
        else:
            take(entry)

    return out


@lru_cache()
def load_preset(name: str) -> dict:
    path = PRESETS_DIR / f"{name}.json"
    try:
        with open(path, "r", encoding="utf-8") as f:
            preset = json.load(f)
    except (OSError, json.JSONDecodeError):
        raise NotFoundError(f"运行模式不存在：{name}")
    preset[PROMPT_DIR_KEY] = PROMPTS_DIR
    return preset


def list_presets() -> list[dict]:
    out = []
    for path in sorted(PRESETS_DIR.glob("*.json")):
        preset = load_preset(path.stem)
        out.append({
            "name": preset["name"],
            "label": preset.get("label", preset["name"]),
            "description": preset.get("description", ""),
            "tools": preset.get("tools", []),
            "max_steps": preset.get("max_steps", settings.harness_max_steps),
        })
    return out


def _needs_external_providers(requested: list, builtin_specs: dict[str, ToolSpec]) -> set[str] | None:
    """Determine which external MCP servers a tool list could match.

    Returns:
      - `None` if no external providers can possibly match (e.g. `deepresearch`, `minimal`),
        avoiding any subprocess startup overhead.
      - `{"*"}` if all configured MCP providers should be queried.
      - A specific set of server names if only named wildcards/prefixes are requested.
    """
    builtin_modules = {s.module for s in builtin_specs.values()}
    wanted: set[str] = set()
    for raw in requested:
        entry = str(raw)
        if entry in ("*", "mcp:*"):
            return {"*"}
        if entry.endswith(":*"):
            mod = entry[:-2].removeprefix("mcp:")
            if mod not in builtin_modules:
                wanted.add(mod)
        elif entry not in builtin_specs:
            return {"*"}
    return wanted or None


class ToolRegistry:
    """The tools one session actually has, and the pipeline that runs them."""

    def __init__(
        self,
        name: str = "",
        *,
        definition: dict | None = None,
        runtime=None,
        capabilities=None,
        workspace_root: str = "",
        providers: list[Any] | None = None,
        mcp_configs: dict | None = None,
    ):
        definition = definition if definition is not None else load_preset(name or settings.harness_preset)
        self.capabilities = capabilities if capabilities is not None else getattr(runtime, "capabilities", None)
        self.definition = definition
        limit = settings.harness_max_steps
        self.max_steps = min(int(definition.get("max_steps", limit)), limit)

        builtins = dict(load_specs())
        requested = definition.get("tools", [])
        self._providers: list[Any] = list(providers or ())

        if providers is None and settings.harness_mcp_enabled:
            wanted = _needs_external_providers(requested, builtins)
            if wanted is not None and (runtime is not None or mcp_configs is not None):
                from harness.mcp.provider import MCPToolProvider, load_mcp_configs

                configs = mcp_configs if mcp_configs is not None else load_mcp_configs(
                    runtime=runtime,
                    workspace_root=workspace_root,
                )
                for server_name, cfg in configs.items():
                    if "*" in wanted or server_name in wanted:
                        self._providers.append(MCPToolProvider(cfg))

        self._deferred = {}
        self._loaded: list[str] = []
        self._max_active_mcp = 2
        self._runtime = runtime
        lazy = providers is None and ("*" in requested or "mcp:*" in requested)
        available = dict(builtins)
        for provider in self._providers:
            if lazy:
                if not provider.config.disabled and (not self.capabilities or self.capabilities.mcp):
                    self._deferred[provider.config.name] = provider
                continue
            for spec in provider.specs(runtime=runtime):
                if spec.name in builtins:
                    logger.warning(
                        "[harness] provider %s tool %r collides with builtin; prefixing",
                        getattr(provider, "name", "?"),
                        spec.name,
                    )
                    spec = replace(spec, name=f"{spec.module}__{spec.name}")
                available[spec.name] = spec

        self._specs: dict[str, ToolSpec] = {}
        for tool_name in expand_tools(requested, available):
            spec = available.get(tool_name)
            if spec is None:
                logger.warning(
                    "[harness] %r lists unknown tool %r", definition.get("name", "?"), tool_name
                )
                continue
            if self.capabilities and not self.capabilities.permits(spec):
                continue
            if spec.source == "builtin":
                if runtime is not None and spec.module == "shell":
                    if not runtime.shell:
                        continue
                    if runtime.mode == "local":
                        spec = replace(
                            spec,
                            description=(
                                f"在工作区用本机 {runtime.shell} 执行单行命令，返回退出码和输出。"
                                "命令有超时，退出后清理子进程。复杂命令需要用户批准。"
                            ),
                        )
                elif _gated_off(spec.module):
                    continue
            self._specs[tool_name] = spec

        if self._deferred:
            names = sorted(self._deferred, key=lambda name: (name == "desktop", name in ("browser", "playwright"), name))
            self._specs["mcp_discover"] = ToolSpec(
                name="mcp_discover", module="discovery", permission=PERMISSION_READ,
                description="按需加载一个服务的工具。优先专用服务，其次浏览器，最后 desktop；权限拒绝不可绕过。",
                parameters={"type": "object", "properties": {"server": {"type": "string", "enum": names}},
                            "required": ["server"], "additionalProperties": False},
                handler=self.discover,
            )

    async def discover(self, ctx, server: str):
        provider = self._deferred.get(server)
        if provider is None:
            return ToolResult("MCP 服务不可用", is_error=True)
        if server in self._loaded:
            # Refresh LRU position without altering schemas (preserves prompt prefix cache).
            self._loaded.remove(server)
            self._loaded.append(server)
        else:
            specs = await asyncio.to_thread(provider.specs, runtime=self._runtime)
            if provider.last_error:
                return ToolResult("服务发现失败：" + provider.last_error, is_error=True)
            while len(self._loaded) >= self._max_active_mcp:
                evicted = self._loaded.pop(0)
                self._specs = {
                    name: spec for name, spec in self._specs.items()
                    if not (spec.source.startswith("mcp:") and spec.module == evicted)
                }
            for spec in specs:
                if self.capabilities and not self.capabilities.permits(spec):
                    continue
                if spec.name not in self._specs and not (server != "desktop" and spec.name.startswith("desktop_")):
                    self._specs[spec.name] = spec
            self._loaded.append(server)
        names = [spec.name for spec in self._specs.values() if spec.source == provider.name]
        return ToolResult(json.dumps({"server": server, "tools": names}, ensure_ascii=False))

    def reset_discovery(self):
        if self._loaded:
            loaded = set(self._loaded)
            self._specs = {name: spec for name, spec in self._specs.items()
                           if not (spec.source.startswith("mcp:") and spec.module in loaded)}
            self._loaded.clear()

    @property
    def name(self) -> str:
        return self.definition.get("name", "")

    @property
    def allowed_skills(self) -> list[str] | None:
        """Skill names this definition exposes. `None` means every skill."""
        allowed = self.definition.get("skills")
        return None if allowed is None else [str(s) for s in allowed]

    def restrict_to(self, allowed):
        self._specs = {name: spec for name, spec in self._specs.items() if name in allowed}

    def __contains__(self, name: str) -> bool:
        return name in self._specs

    def get(self, name: str) -> ToolSpec:
        spec = self._specs.get(name)
        if spec is None:
            raise NotFoundError(f"未注册的工具：{name}")
        return spec

    def schemas(self) -> list[dict]:
        """The `tools` array for a provider request."""
        return [spec.to_wire() for spec in self._specs.values()]

    def describe(self) -> list[dict]:
        """Registry contents for UI / CLI inspection."""
        return [spec.describe() for spec in self._specs.values()]

    def mcp_status(self) -> list[dict]:
        """Status summary of every external MCP provider attached to this registry."""
        out = []
        for provider in self._providers:
            if hasattr(provider, "status"):
                status = provider.status()
                status["deferred"] = status["name"] in self._deferred and status["name"] not in self._loaded
                out.append(status)
        return out

    def guard_for(self, spec: ToolSpec):
        """Return the first provider-attached `ToolGuard` matching `spec`, if any."""
        for provider in self._providers:
            guard = getattr(provider, "guard", None)
            if guard is not None and guard.matches(spec):
                return guard
        return None

    def revoke_desktop(self):
        for provider in self._providers:
            if getattr(provider, "name", "") == "mcp:desktop":
                provider.close()

    def on_turn_end(self) -> None:
        """Release turn-scoped external capability leases (such as Desktop grants)."""
        self.revoke_desktop()

    def close(self) -> None:
        """Shut down any external provider connections / subprocesses."""
        for provider in self._providers:
            if hasattr(provider, "close"):
                try:
                    provider.close()
                except Exception:
                    pass

    def system_prompt(self) -> str:
        filename = self.definition.get("system_prompt", "system.md")
        directory = self.definition.get(PROMPT_DIR_KEY, PROMPTS_DIR)
        try:
            with open(Path(directory) / filename, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError as e:
            raise ValidationError(f"系统提示词无法读取（{filename}）：{e}")

    async def execute(self, name: str, raw_arguments: str, ctx: ToolContext) -> tuple[str, bool]:
        """Run one call and return its text and error flag."""
        result = await self.execute_result(name, raw_arguments, ctx)
        return result.content, result.is_error

    async def execute_result(self, name: str, raw_arguments: str, ctx: ToolContext) -> ToolResult:
        """Run one call and preserve its optional observation metadata."""
        spec = self.get(name)
        if self.capabilities:
            if not self.capabilities.permits(spec):
                return ToolResult("运行环境不允许此工具", is_error=True, denied=True)
            if spec.source == "builtin" and spec.module == "shell":
                native = getattr(ctx.sandbox, "native", False) is True
                if native != (self.capabilities.shell == "host"):
                    return ToolResult("命令执行器与授权不匹配", is_error=True, denied=True)
        try:
            args = parse_arguments(raw_arguments)
            if spec.validate_signature:
                _reject_unknown_arguments(spec, args)
            else:
                validate_schema_arguments(spec.parameters, args, spec.name)
            result = await spec.handler(ctx, **args)
            return result if isinstance(result, ToolResult) else ToolResult(str(result))
        except AppError as e:
            return ToolResult(f"错误：{e.message}", is_error=True)
        except TypeError as e:
            return ToolResult(f"错误：参数不符合 {name} 的定义（{e}）", is_error=True)
        except Exception as e:
            logger.exception("[harness] tool %s failed", name)
            return ToolResult(f"错误：{name} 执行失败（{e.__class__.__name__}: {e}）", is_error=True)


def _gated_off(module: str) -> bool:
    setting = _MODULE_GATES.get(module)
    return setting is not None and not getattr(settings, setting)


def parse_arguments(raw: str) -> dict:
    """Decode the JSON string a model wrote as a call's arguments."""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        args = json.loads(text)
    except json.JSONDecodeError:
        try:
            args = json.loads(text, strict=False)   # literal newlines and tabs
        except json.JSONDecodeError as e:
            raise ValidationError(_argument_error(text, e))
    if not isinstance(args, dict):
        raise ValidationError("参数必须是一个 JSON 对象")
    return args


def _argument_error(text: str, e: json.JSONDecodeError) -> str:
    if e.msg.startswith("Unterminated string") or e.pos >= len(text.rstrip()):
        return (
            f"参数在第 {len(text)} 个字符处戛然而止（{e.msg}），说明这次调用的输出"
            "超过了单次上限、被截断了，不是写错了格式。请不要原样重试："
            "把内容拆成几次较小的调用（先写一部分，再用 edit 逐段追加）。"
        )
    return f"参数不是合法 JSON：{e}"


def _reject_unknown_arguments(spec: ToolSpec, args: dict) -> None:
    """Drop nothing silently: an unexpected argument means a misread contract."""
    accepted = set(inspect.signature(spec.handler).parameters) - {"ctx"}
    unknown = set(args) - accepted
    if unknown:
        raise ValidationError(
            f"{spec.name} 不接受参数 {sorted(unknown)}，可用参数：{sorted(accepted)}"
        )

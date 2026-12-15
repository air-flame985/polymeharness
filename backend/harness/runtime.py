"""Runtime decisions are made by the host. Session data may narrow, never grant."""
import os
from dataclasses import dataclass
from pathlib import Path

from core.config import get_settings
from core.errors import ValidationError
from harness import events as ev


def host_mode():
    # Deliberately ignore project .env for this trust boundary.
    mode = os.environ.get("HARNESS_RUNTIME", "auto").strip().lower()
    if mode not in {"local", "auto", "cloud"}:
        raise ValidationError("HARNESS_RUNTIME 只能为 auto、local 或 cloud")
    return mode


def directory_id(root):
    try:
        path = Path(root)
        if not path.is_dir() or path.resolve() != path:
            raise ValidationError("项目目录不存在或路径已变化")
        stat = path.stat()
        return [stat.st_dev, stat.st_ino]
    except OSError as exc:
        raise ValidationError("无法核实工作区目录") from exc


@dataclass(frozen=True)
class RuntimeCapabilities:
    shell: str
    desktop: bool
    mcp: bool
    isolation: str = "none"

    def delegated(self):
        shell = "restricted" if self.shell == "restricted" else "disabled"
        return RuntimeCapabilities(shell, False, False, self.isolation)

    def permits(self, spec):
        if spec.source.startswith("mcp:"):
            return self.mcp and (spec.module != "desktop" or self.desktop)
        if spec.source == "builtin" and spec.module == "shell":
            return self.shell in ("host", "restricted")
        return True


@dataclass(frozen=True)
class RuntimeProfile:
    mode: str = "cloud"
    project: str = ""
    identity: tuple = ()
    legacy: bool = False

    @classmethod
    def local(cls, root=None):
        if host_mode() == "cloud":
            raise ValidationError("云端部署不允许本地运行环境")
        if root is None:
            return cls("local")
        try:
            candidate = Path(root).expanduser()
            if candidate.drive.startswith("\\\\"):
                raise ValidationError("请选择本地项目目录")
            path = candidate.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValidationError("项目目录无法解析") from exc
        if path == path.parent or path.drive.startswith("\\\\"):
            raise ValidationError("请选择本地项目子目录")
        if path.is_relative_to(Path(get_settings().var_dir).resolve()):
            raise ValidationError("不能将 Harness 运行数据目录作为项目")
        return cls("local", str(path), tuple(directory_id(path)))

    @property
    def desktop(self):
        return (self.mode == "local" or self.legacy) and get_settings().harness_desktop_enabled

    @property
    def shell(self):
        enabled = get_settings().harness_shell_enabled
        if enabled is False:
            return ""
        if self.mode == "local":
            return "PowerShell" if os.name == "nt" else "Bash"
        return "Restricted" if enabled and os.name == "posix" else ""

    @property
    def capabilities(self):
        shell = "disabled"
        if self.shell:
            shell = "host" if self.mode == "local" else "restricted"
        return RuntimeCapabilities(shell, self.desktop, get_settings().harness_mcp_enabled)

    def snapshot(self):
        return {"mode": self.mode, "workspace_kind": "project" if self.project else "managed",
                "root": self.project, "identity": list(self.identity),
                "shell": self.shell, "desktop": self.desktop,
                "shell_mode": self.capabilities.shell, "isolation": self.capabilities.isolation}

    @classmethod
    def restore(cls, log, *, local_allowed=False):
        start = next((e for e in log if e.type == ev.SESSION_START), None)
        info = start.data.get("runtime") if start else None
        if not info:
            # Legacy CLI sessions keep their private workspace and restricted backend.
            return cls(legacy=local_allowed and host_mode() != "cloud")
        if info["mode"] == "cloud":
            return cls()
        if not local_allowed or info["mode"] != "local":
            raise ValidationError("此入口不能恢复本机会话")
        profile = cls.local(info["root"] or None)
        if profile.project != info["root"] or list(profile.identity) != info["identity"]:
            raise ValidationError("工作区目录身份已变化，请重新打开项目")
        return profile

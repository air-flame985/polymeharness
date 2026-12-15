"""Per-session workspace: the only directory a session's tools can see.

Containment reuses `core.paths.contained_path`, the same check that guards
public uploads (which re-exports it from `services.storage_service`) — one
implementation, so a fix to the path logic protects both surfaces.
"""
import logging
import os
import shutil
from dataclasses import dataclass
from stat import S_ISREG
from pathlib import Path
from harness.runtime import directory_id

from core.config import get_settings
from core.errors import ValidationError
from core.paths import contained_path

settings = get_settings()
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReviewedFile:
    path: str
    version: tuple[int, ...] | None

    @staticmethod
    def version_of(info: os.stat_result) -> tuple[int, ...]:
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    @classmethod
    def capture(cls, path: str):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return cls(path, None)
        if not S_ISREG(info.st_mode):
            raise ValidationError("自动审查仅支持普通文件")
        # Use handle metadata on both sides of the comparison. On Windows,
        # lstat and fstat can disagree about timestamps for the same file.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
        finally:
            os.close(fd)
        if not S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
            raise ValidationError("获取审查状态时文件已被替换，请重新确认")
        return cls(path, cls.version_of(opened))

    def check_open_file(self, file) -> None:
        if self.version_of(os.fstat(file.fileno())) != self.version:
            raise ValidationError("自动审批后文件已经变化，请重新确认")


class Workspace:
    """A session's private directory under `var/harness/workspaces/`."""

    def __init__(self, session_id: str, profile=None):
        self.session_id = session_id
        self.project = bool(profile and profile.project)
        self._identity = profile.identity if self.project else ()
        self._root = profile.project if self.project else os.path.join(settings.harness_workspace_dir, session_id)

    @property
    def root(self) -> str:
        return self._root

    def ensure(self) -> str:
        if self.project:
            if tuple(directory_id(self._root)) != self._identity:
                raise ValidationError("项目目录已变化，请重新打开项目")
        else:
            os.makedirs(self._root, exist_ok=True)
        return self._root

    def resolve(self, relative: str) -> str:
        """Absolute path inside the workspace, or `ValidationError`.

        This is the boundary the whole sandbox rests on: every file tool goes
        through it, and `..`, absolute paths and symlinks out are all rejected.
        """
        path = relative or "."
        # `contained_path` strips a leading slash, which is right for serving a
        # URL but wrong here: it would quietly turn "/etc/passwd" into
        # "<workspace>/etc/passwd" and report success for a path the model
        # never asked for. Say no instead, so the model corrects itself.
        if os.path.isabs(path) or os.path.splitdrive(path)[0] or (os.name == "nt" and ":" in path):
            raise ValidationError(f"请使用相对工作区的路径，不接受绝对路径：{relative}")

        target = contained_path(self.ensure(), path)
        if target is None:
            raise ValidationError(f"路径越界，工作区之外不可访问：{relative}")
        if self.project:
            resolved = Path(target)
            if (resolved.is_relative_to(Path(settings.var_dir).resolve())
                    or any(p.casefold() in {".git", ".env"} or
                           (p.casefold().startswith(".env.") and p.casefold() != ".env.example")
                           for p in resolved.relative_to(self.root).parts)):
                raise ValidationError("项目文件工具禁止访问凭证、Git 内部目录和运行数据")
        return target

    def relative(self, absolute: str) -> str:
        """Path as the model should see it — workspace-relative, never the host's."""
        try:
            return os.path.relpath(absolute, os.path.realpath(self._root))
        except ValueError:
            return absolute

    def usage_bytes(self) -> int:
        total = 0
        for dirpath, _, filenames in os.walk(self._root):
            for name in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    continue
        return total

    def check_quota(self, incoming_bytes: int = 0) -> None:
        limit = settings.harness_workspace_quota_mb * 1024 * 1024
        if incoming_bytes > limit or (not self.project and self.usage_bytes() + incoming_bytes > limit):
            raise ValidationError(
                f"工作区超出配额（上限 {settings.harness_workspace_quota_mb} MB），请先清理文件"
            )

    def destroy(self) -> None:
        """Remove the workspace. Safe to call when it was never created."""
        if self.project or not os.path.isdir(self._root):
            return
        # Refuse to delete anything that is not actually under the workspace
        # root — a corrupted session id must not turn into an rm -rf elsewhere.
        root = Path(settings.harness_workspace_dir).resolve()
        path = Path(self._root)
        if (path.resolve().parent != root or path.resolve() != root / self.session_id
                or path.name != self.session_id or path.is_symlink()):
            logger.error("[harness] refusing to destroy suspicious workspace %r", self.session_id)
            return
        shutil.rmtree(self._root, ignore_errors=True)

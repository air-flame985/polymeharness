"""Filesystem tool handlers.

Every path argument goes through `ctx.workspace.resolve()`, which raises when
it escapes the session's directory. No handler here builds a path any other
way — that is the invariant the sandbox rests on.
"""
import os
import re
from pathlib import Path
from io import StringIO
from operator import index
from stat import S_ISREG

from core.errors import NotFoundError, ValidationError
from harness.attachments import AttachmentStore
from harness.tools.base import ToolContext, ToolResult

MAX_READ_LINES = 400
MAX_LINE_CHARS = 2000
MAX_GLOB_RESULTS = 200
MAX_GREP_MATCHES = 100
MAX_FILE_BYTES = 2 * 1024 * 1024      # refuse to feed a huge blob into context


def _file_kind(header: bytes) -> str:
    if header.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")):
        return "image"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image"
    if header.startswith(b"%PDF-"):
        return "PDF"
    if header.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "ZIP 或 Office 文档"
    if b"\x00" in header or header.startswith((b"\x1f\x8b", b"\xd0\xcf\x11\xe0")):
        return "二进制文件"
    return "text"


async def read(ctx: ToolContext, path: str, offset: int = 1, limit: int = 0) -> ToolResult:
    target = ctx.workspace.resolve(path)
    try:
        info = os.stat(target)
    except (FileNotFoundError, NotADirectoryError):
        raise NotFoundError(f"文件不存在：{path}") from None
    if not S_ISREG(info.st_mode):
        raise NotFoundError(f"文件不存在：{path}")
    limit = index(limit or MAX_READ_LINES)
    start = max(1, int(offset or 1))
    observation = {
        "path": ctx.workspace.relative(target),
        "offset": start,
        "limit": limit,
        "mtime_ns": info.st_mtime_ns,
        "size": info.st_size,
    }
    if ctx.find_prior_read is not None:
        source_seq = ctx.find_prior_read(observation)
        if source_seq is not None:
            return ToolResult(
                "文件自上次读取以来未变化。请使用本会话中该文件相同范围的早前 read 结果。",
                file_observation={**observation, "source_result_seq": source_seq},
            )

    # Sniff only after the text reuse check. Images have their own size cap.
    with open(target, "rb") as f:
        before = os.fstat(f.fileno())
        header = f.read(4096)
        kind = _file_kind(header)
        if kind == "image":
            if ctx.can_view_image is None or not ctx.can_view_image(path):
                raise ValidationError("识别到图片，当前工具权限不允许通过 read 查看图片")
            return await view_image(ctx, path)
        if kind != "text":
            raise ValidationError(f"识别到 {kind}，read 暂不支持提取此格式的内容")
        if info.st_size > MAX_FILE_BYTES:
            raise ValidationError(f"文件过大（超过 {MAX_FILE_BYTES // 1024 // 1024} MB），无法读取：{path}")
        data = header + f.read(MAX_FILE_BYTES + 1 - len(header))
        after = os.fstat(f.fileno())

    if len(data) > MAX_FILE_BYTES:
        raise ValidationError("读取时文件超出文本大小限制")
    try:
        lines = StringIO(data.decode("utf-8"), newline=None).readlines()
    except UnicodeDecodeError:
        raise ValidationError("无法读取该二进制文件或非 UTF-8 文本，请先转换格式") from None

    # A read that overlaps a write cannot establish a reusable observation.
    expected = (info.st_mtime_ns, info.st_size)
    if (before.st_mtime_ns, before.st_size) != expected or (after.st_mtime_ns, after.st_size) != expected:
        observation = None

    window = lines[start - 1 : start - 1 + limit]
    if not window:
        return ToolResult(
            f"[{path} 共 {len(lines)} 行，第 {start} 行起没有内容]",
            file_observation=observation,
        )

    body = "\n".join(
        f"{start + i:>6}\t{line.rstrip(chr(10))[:MAX_LINE_CHARS]}"
        for i, line in enumerate(window)
    )
    if start - 1 + limit < len(lines):
        body += f"\n[已截断：文件共 {len(lines)} 行，使用 offset 继续读取]"
    return ToolResult(body, file_observation=observation)


async def write(ctx: ToolContext, path: str, content: str) -> str:
    target = ctx.workspace.resolve(path)
    if ctx.reviewed_file is not None and target != ctx.reviewed_file.path:
        raise ValidationError("自动审批后目标路径已变化，请重新确认")
    ctx.workspace.check_quota(len(content.encode("utf-8")))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    _write_text(ctx, path, target, content)
    return f"已写入 {ctx.workspace.relative(target)}（{len(content)} 字符）"


def _write_text(ctx: ToolContext, path: str, target: str, content: str) -> None:
    reviewed = ctx.reviewed_file
    if reviewed is None:
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return
    if target != reviewed.path or ctx.workspace.resolve(path) != reviewed.path:
        raise ValidationError("自动审批后目标路径已变化，请重新确认")
    if reviewed.version is None:
        try:
            with open(target, "x", encoding="utf-8") as f:
                f.write(content)
        except FileExistsError:
            raise ValidationError("自动审批仅允许新建文件，目标现已存在，请重新确认") from None
        return
    try:
        # Opening in update mode preserves the original until its version is checked.
        with open(target, "r+", encoding="utf-8") as f:
            reviewed.check_open_file(f)
            f.write(content)
            f.truncate()
    except FileNotFoundError:
        raise ValidationError("自动审批后文件已不存在，请重新确认") from None


async def edit(
    ctx: ToolContext, path: str, old_string: str, new_string: str, replace_all: bool = False
) -> str:
    target = ctx.workspace.resolve(path)
    if not os.path.isfile(target):
        raise NotFoundError(f"文件不存在：{path}")

    with open(target, "r", encoding="utf-8", errors="replace") as f:
        original = f.read()

    hits = original.count(old_string)
    if hits == 0:
        raise ValidationError(f"未找到要替换的内容，请先用 read 确认原文：{path}")
    if hits > 1 and not replace_all:
        raise ValidationError(
            f"原文在 {path} 中出现 {hits} 次，无法确定替换哪一处；"
            "请提供更长的唯一片段，或把 replace_all 设为 true"
        )

    updated = original.replace(old_string, new_string) if replace_all \
        else original.replace(old_string, new_string, 1)
    ctx.workspace.check_quota(max(0, len(updated.encode("utf-8")) - len(original.encode("utf-8"))))
    _write_text(ctx, path, target, updated)
    return f"已修改 {ctx.workspace.relative(target)}（替换 {hits if replace_all else 1} 处）"


async def glob(ctx: ToolContext, pattern: str) -> str:
    root = ctx.workspace.ensure()
    if not pattern or Path(pattern).anchor or ".." in Path(pattern).parts:
        raise ValidationError("glob 仅接受工作区内的相对路径")
    matches = Path(root).glob(pattern)
    inside = []
    for m in matches:
        try:
            ctx.workspace.resolve(ctx.workspace.relative(m))
        except ValidationError:
            continue
        inside.append(m)

    if not inside:
        return f"没有匹配 {pattern} 的文件"

    inside.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    shown = inside[:MAX_GLOB_RESULTS]
    body = "\n".join(ctx.workspace.relative(p) for p in shown)
    if len(inside) > len(shown):
        body += f"\n[共 {len(inside)} 项，仅显示前 {len(shown)} 项]"
    return body


async def grep(ctx: ToolContext, pattern: str, path: str = "", glob: str = "") -> str:
    try:
        regex = re.compile(pattern)
    except re.error as e:
        raise ValidationError(f"正则表达式无效：{e}")

    base = ctx.workspace.resolve(path or ".")
    files = [base] if os.path.isfile(base) else _walk_files(base)

    matches: list[str] = []
    for filepath in files:
        rel = ctx.workspace.relative(filepath)
        if glob and not _matches_glob(rel, glob):
            continue
        try:
            target = ctx.workspace.resolve(rel)
            if not S_ISREG(os.stat(target).st_mode):
                continue
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                for lineno, line in enumerate(f, start=1):
                    if regex.search(line):
                        matches.append(f"{rel}:{lineno}: {line.rstrip()[:MAX_LINE_CHARS]}")
                        if len(matches) >= MAX_GREP_MATCHES:
                            matches.append(f"[命中过多，仅显示前 {MAX_GREP_MATCHES} 条]")
                            return "\n".join(matches)
        except (OSError, ValidationError):
            continue      # unreadable or binary-ish file: skip, do not fail the search

    return "\n".join(matches) if matches else f"没有匹配 {pattern} 的内容"


def _walk_files(root: str) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "node_modules"
                       and not getattr(os.path, "isjunction", lambda _: False)(os.path.join(dirpath, d))]
        out.extend(os.path.join(dirpath, name) for name in filenames)
    return out


def _matches_glob(relative: str, pattern: str) -> bool:
    from fnmatch import fnmatch
    return fnmatch(relative, pattern) or fnmatch(os.path.basename(relative), pattern)


async def view_image(ctx: ToolContext, path: str) -> ToolResult:
    ref = AttachmentStore(ctx.workspace).reference(path)
    return ToolResult(f"工作区图片 {path}，{ref['media_type']}，{ref['size']} 字节", file_observation=ref)


HANDLERS = {"view_image": view_image, "read": read, "write": write, "edit": edit, "glob": glob, "grep": grep}

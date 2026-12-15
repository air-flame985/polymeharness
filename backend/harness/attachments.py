"""Workspace and tool observation images."""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from PIL import Image

from core.errors import ValidationError

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_IMAGES = 4
FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


@dataclass(frozen=True)
class BinaryContent:
    data: bytes
    media_type: str


def _check_size(image):
    if image.width * image.height > MAX_PIXELS:
        raise ValidationError("图片超过 2000 万像素，请缩小后重试")


def clipboard_png(image: Image.Image) -> bytes:
    _check_size(image)
    output = BytesIO()
    image.convert("RGBA").save(output, format="PNG")
    if output.tell() > MAX_BYTES:
        raise ValidationError("图片超过 8 MiB，请缩小后重试")
    return output.getvalue()


def _inspect(data):
    if len(data) > MAX_BYTES:
        raise ValidationError("图片超过 8 MiB")
    try:
        with Image.open(BytesIO(data), formats=FORMATS) as image:
            _check_size(image)
            if getattr(image, "is_animated", False):
                raise ValidationError("仅支持静态图片")
            image.load()
            return Image.MIME[image.format]
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValidationError("图片损坏或格式不支持，请使用 PNG、JPEG、GIF 或 WebP") from exc


class AttachmentStore:
    def __init__(self, workspace):
        self.workspace = workspace

    def save_clipboard(self, data: bytes) -> dict:
        if _inspect(data) != "image/png":
            raise ValidationError("剪贴板图片应先转换为 PNG")
        return self._persist(data, "image/png", source="clipboard")

    def save_tool_image(self, data: bytes, *, label: str = "") -> dict:
        """Persist a tool-returned image (e.g. MCP screenshot/chart) by SHA-256."""
        media_type = _inspect(data)
        ref = self._persist(data, media_type, source="tool")
        if label:
            ref["label"] = label[:80]
        return ref

    def _persist(self, data: bytes, media_type: str, *, source: str) -> dict:
        digest = sha256(data).hexdigest()
        ext = _EXTENSIONS.get(media_type, ".png")
        path = f".polyme/attachments/{digest}{ext}"
        target = Path(self.workspace.resolve(path))
        if target != Path(self.workspace.root).resolve() / path:
            raise ValidationError("附件路径不能重定向")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if self._read(path) != data:
                raise ValidationError("已有附件内容已变化，未覆盖")
        else:
            self.workspace.check_quota(len(data))
            with target.open("xb") as output:
                output.write(data)
        return dict(path=path, sha256=digest, size=len(data), media_type=media_type, source=source)

    def _read(self, path):
        target = Path(self.workspace.resolve(path))
        if not target.is_file():
            raise ValidationError("图片不存在或不是普通文件")
        with target.open("rb") as image:
            return image.read(MAX_BYTES + 1)

    def reference(self, path):
        data = self._read(path)
        return dict(path=path, sha256=sha256(data).hexdigest(), size=len(data),
                    media_type=_inspect(data), source="workspace")

    def load(self, ref):
        data = self._read(ref["path"])
        if len(data) > MAX_BYTES or sha256(data).hexdigest() != ref["sha256"]:
            raise ValidationError("图片已变化，请重新查看")
        return BinaryContent(data, ref["media_type"])

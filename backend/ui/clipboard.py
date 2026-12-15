"""Read the clipboard only on an explicit paste keypress."""
import sys

from PIL import Image, ImageGrab

from core.errors import ValidationError
from harness.attachments import clipboard_png


def read_clipboard() -> bytes | str:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        user = ctypes.WinDLL("user32")
        # CF_DIB / CF_DIBV5 / PNG. Do not open paths from CF_HDROP.
        if not any(user.IsClipboardFormatAvailable(fmt) for fmt in
                   (8, 17, user.RegisterClipboardFormatW("PNG"))):
            if not user.IsClipboardFormatAvailable(13):
                raise ValidationError("请复制图片本身或文本，暂不支持粘贴文件路径列表")
            kernel = ctypes.WinDLL("kernel32")
            user.GetClipboardData.restype = wintypes.HANDLE
            kernel.GlobalLock.argtypes = kernel.GlobalUnlock.argtypes = [wintypes.HANDLE]
            kernel.GlobalLock.restype = ctypes.c_void_p
            if not user.OpenClipboard(None):
                raise ValidationError("剪贴板正忙，请重试")
            try:
                handle = user.GetClipboardData(13)
                ptr = kernel.GlobalLock(handle) if handle else None
                if not ptr:
                    raise ValidationError("无法读取剪贴板文字")
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel.GlobalUnlock(handle)
            finally:
                user.CloseClipboard()
    image = ImageGrab.grabclipboard()
    if not isinstance(image, Image.Image):
        raise ValidationError("剪贴板中没有可用图片")
    with image:
        return clipboard_png(image)

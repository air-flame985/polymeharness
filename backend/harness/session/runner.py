"""Identify the local CLI runner and check whether it has exited."""
import os
import socket

from core.errors import ConflictError


def current_runner() -> dict:
    return {"host": socket.gethostname(), "pid": os.getpid()}


def require_exited_runner(runner: dict) -> None:
    pid = runner.get("pid")
    if runner.get("host") != socket.gethostname() or type(pid) is not int or not 0 < pid < 2**31:
        raise ConflictError("无法确认原执行进程属于本机，未结束回合")
    try:
        running = pid == os.getpid() or _process_is_running(pid)
    except OSError as error:
        raise ConflictError("无法确认原执行进程已经退出，未结束回合") from error
    if running:
        raise ConflictError(f"进程 {pid} 仍在运行，未结束回合")


def _process_is_running(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    # On Windows os.kill(pid, 0) is not a liveness probe. A synchronization-only
    # handle lets us poll the process without sending it a signal.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    synchronize = 0x00100000
    invalid_parameter = 87
    wait_object_0 = 0
    wait_timeout = 258
    handle = kernel.OpenProcess(synchronize, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == invalid_parameter:
            return False  # PID no longer exists.
        raise ctypes.WinError(error)
    try:
        state = kernel.WaitForSingleObject(handle, 0)
        if state == wait_object_0:
            return False
        if state == wait_timeout:
            return True
        raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)

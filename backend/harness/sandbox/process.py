"""User-authorized native commands. A job controls lifetime, not filesystem access."""
import asyncio
import os
import subprocess
import sys
from pathlib import Path

from core.config import get_settings
from core.errors import ValidationError
from harness.sandbox.base import ExecResult
from harness.sandbox.local import LocalSandbox, _kill_tree

# Only this fixed bootstrap runs before assignment to the Windows Job.
# The parent withholds stdin (the approved command) until assignment succeeds.
_BOOT = """
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
$script = [Console]::In.ReadToEnd()
if (!$script) { exit 1 }
& ([scriptblock]::Create($script))
$ok = $?
if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }
if (!$ok) { exit 1 }
"""


def _attach_job(pid):
    import win32api
    import win32con
    import win32job

    from uuid import uuid4
    job = win32job.CreateJobObject(None, "polyme-" + uuid4().hex)
    try:
        cls = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, cls)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, cls, info)
        handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, handle)
        finally:
            handle.Close()
        return job
    except Exception:
        job.Close()
        raise


async def _drain(stream, cap):
    data = bytearray()
    while chunk := await stream.read(16384):
        if len(data) <= cap:
            data.extend(chunk[:cap + 1 - len(data)])
    return data


def _output(data, cap):
    # Prevent untrusted terminal control sequences in the REPL and replays.
    return "".join(c for c in data[:cap].decode("utf-8", "replace")
                   if c.isprintable() or c in "\n\t")


def _environment():
    allowed = {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
               "TEMP", "TMP", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMDATA",
               "LANG", "LC_ALL", "USERNAME", "VIRTUAL_ENV"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    return env


class LocalProcessSandbox(LocalSandbox):
    native = True

    async def run(self, command: str, timeout: int = 0) -> ExecResult:
        settings = get_settings()
        if type(timeout) is not int or timeout < 0 or not isinstance(command, str) or not command.strip():
            raise ValidationError("命令或超时参数无效")
        seconds = min(timeout or settings.harness_shell_timeout_seconds, settings.harness_shell_timeout_seconds)
        cap = settings.harness_shell_max_output_bytes
        windows = os.name == "nt"
        if windows:
            exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            argv = [str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _BOOT]
            options = {"creationflags": subprocess.CREATE_NO_WINDOW}
        else:
            argv = ["/bin/bash", "--noprofile", "--norc", "-c", command]
            options = {"start_new_session": True}
        pipe = asyncio.subprocess.PIPE
        spawn = asyncio.create_task(asyncio.create_subprocess_exec(
            *argv, cwd=self._workspace.ensure(), env=_environment(), **options,
            stdin=pipe if windows else asyncio.subprocess.DEVNULL, stdout=pipe, stderr=pipe))
        job = None
        timed_out = False
        try:
            proc = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            proc = await spawn
            if windows:
                proc.kill()
            else:
                _kill_tree(proc)
            await proc.communicate()
            raise
        except OSError as exc:
            raise ValidationError("本机 Shell 启动失败") from exc
        readers = [asyncio.create_task(_drain(stream, cap)) for stream in (proc.stdout, proc.stderr)]
        try:
            if windows:
                try:
                    job = _attach_job(proc.pid)
                except Exception as exc:
                    raise ValidationError("无法绑定 Windows 进程作业，未发送命令") from exc
                proc.stdin.write(command.encode("utf-8"))
                proc.stdin.close()
            # proc.wait() may wait for inherited pipes even after the leader exits.
            async def wait_for_exit():
                while proc.returncode is None:
                    await asyncio.sleep(0.04)
            try:
                await asyncio.wait_for(wait_for_exit(), seconds)
            except asyncio.TimeoutError:
                timed_out = True
        finally:
            if job is not None:
                job.Close()
            elif not windows:
                _kill_tree(proc)
            elif proc.returncode is None:
                proc.kill()
            try:
                await asyncio.wait_for(asyncio.gather(*readers, proc.wait()), 5)
            except asyncio.TimeoutError as exc:
                raise ValidationError("无法确认进程组已退出，请核实状态，勿重试") from exc
        out, err = (task.result() for task in readers)
        return ExecResult(-1 if timed_out else proc.returncode, _output(out, cap),
                          _output(err, cap), max(len(out), len(err)) > cap, timed_out)

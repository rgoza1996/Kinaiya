"""Cross-platform process identity, liveness, signal groups, and Job Objects."""

from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

IS_WINDOWS = sys.platform == "win32"


@dataclass(frozen=True)
class ProcessIdentity:
    """Process identifier paired with OS creation timestamp to defeat PID reuse."""

    pid: int
    creation_time_100ns: int | None


if IS_WINDOWS:
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000
    _ERROR_ACCESS_DENIED = 5
    _STILL_ACTIVE = 259
    _WAIT_TIMEOUT = 0x00000102

    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL

    def _filetime_to_int(ft: wintypes.FILETIME) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)

    def _read_creation_time(handle: wintypes.HANDLE) -> int | None:
        c = wintypes.FILETIME()
        e = wintypes.FILETIME()
        k = wintypes.FILETIME()
        u = wintypes.FILETIME()
        if not _kernel32.GetProcessTimes(
            handle, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)
        ):
            return None
        return _filetime_to_int(c)


def _linux_proc_starttime(pid: int) -> int | None:
    try:
        raw = open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace").read()
        idx = raw.rfind(")")
        if idx == -1:
            return None
        fields = raw[idx + 2 :].split()
        if len(fields) > 19:
            return int(fields[19])
    except (OSError, ValueError):
        return None
    return None


def is_pid_alive(pid: int, *, expected_creation_time: int | None = None) -> bool:
    """Return True if pid is alive and (when provided) matches original creation time."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            if expected_creation_time is None:
                return True
        if expected_creation_time is not None:
            actual = _linux_proc_starttime(pid)
            if actual is not None and actual != expected_creation_time:
                return False
        return True

    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        if err == _ERROR_ACCESS_DENIED and expected_creation_time is None:
            return True
        return False
    try:
        if _kernel32.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
            return False
        code = wintypes.DWORD(0)
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        if code.value != _STILL_ACTIVE:
            return False
        if expected_creation_time is not None:
            actual = _read_creation_time(handle)
            if actual is None or actual != expected_creation_time:
                return False
        return True
    finally:
        _kernel32.CloseHandle(handle)


def capture_process_identity(pid: int) -> ProcessIdentity | None:
    """Capture a PID and its kernel creation timestamp if currently alive."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if not IS_WINDOWS:
        if not is_pid_alive(pid):
            return None
        return ProcessIdentity(pid=pid, creation_time_100ns=_linux_proc_starttime(pid))

    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not handle:
        return None
    try:
        if _kernel32.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
            return None
        code = wintypes.DWORD(0)
        if (
            not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            or code.value != _STILL_ACTIVE
        ):
            return None
        return ProcessIdentity(pid=pid, creation_time_100ns=_read_creation_time(handle))
    finally:
        _kernel32.CloseHandle(handle)


def popen_creation_flags(*, new_group: bool = True) -> int:
    """Return platform-appropriate subprocess creationflags."""
    if not IS_WINDOWS:
        return 0
    return subprocess.CREATE_NEW_PROCESS_GROUP if new_group else 0


def send_ctrl_break_or_sigint(
    proc: subprocess.Popen[Any] | asyncio.subprocess.Process,
) -> None:
    """Send SIGINT on POSIX or CTRL_BREAK_EVENT on Windows (for CREATE_NEW_PROCESS_GROUP)."""
    if not IS_WINDOWS:
        proc.send_signal(signal.SIGINT)
        return
    proc.send_signal(signal.CTRL_BREAK_EVENT)


class SupervisorJob:
    """Windows Job Object wrapper with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE; no-op on POSIX."""

    def __init__(self, *, kill_on_close: bool = True) -> None:
        self._handle: int | None = None
        if not IS_WINDOWS:
            return
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if kill_on_close:
                info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not _kernel32.SetInformationJobObject(
                    handle,
                    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
            self._handle = int(handle)
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise

    @property
    def handle(self) -> int | None:
        return self._handle

    def assign(
        self,
        proc_or_pid: subprocess.Popen[Any] | asyncio.subprocess.Process | int,
    ) -> None:
        if not IS_WINDOWS or self._handle is None:
            return
        raw_handle = getattr(proc_or_pid, "_handle", None)
        if raw_handle is not None:
            if not _kernel32.AssignProcessToJobObject(
                wintypes.HANDLE(self._handle), wintypes.HANDLE(int(raw_handle))
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            return
        pid = proc_or_pid if isinstance(proc_or_pid, int) else getattr(proc_or_pid, "pid", None)
        if not isinstance(pid, int) or pid <= 0:
            raise ValueError("Invalid process or PID for SupervisorJob.assign")
        proc_handle = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not proc_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not _kernel32.AssignProcessToJobObject(wintypes.HANDLE(self._handle), proc_handle):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _kernel32.CloseHandle(proc_handle)

    def terminate(self, exit_code: int = 1) -> None:
        if not IS_WINDOWS or self._handle is None:
            return
        _kernel32.TerminateJobObject(wintypes.HANDLE(self._handle), exit_code)

    def close(self) -> None:
        if not IS_WINDOWS or self._handle is None:
            self._handle = None
            return
        h, self._handle = self._handle, None
        _kernel32.CloseHandle(wintypes.HANDLE(h))

    def __enter__(self) -> SupervisorJob:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def terminate_process_tree(
    proc_or_pid: subprocess.Popen[Any] | asyncio.subprocess.Process | int,
    *,
    job_handle: SupervisorJob | int | None = None,
    graceful_timeout_s: float = 3.0,
) -> None:
    """Gracefully signal then forcibly terminate a process (and job tree when bound)."""
    if not IS_WINDOWS:
        if isinstance(proc_or_pid, int):
            pid = proc_or_pid
            for sig, wait_s in ((signal.SIGTERM, graceful_timeout_s), (signal.SIGKILL, 1.0)):
                try:
                    os.killpg(pid, sig)
                except OSError:
                    try:
                        os.kill(pid, sig)
                    except OSError:
                        return
                deadline = time.monotonic() + wait_s
                while time.monotonic() < deadline:
                    if not is_pid_alive(pid):
                        return
                    time.sleep(0.05)
            return
        if proc_or_pid.returncode is not None:
            return
        try:
            proc_or_pid.send_signal(signal.SIGINT)
        except OSError:
            pass
        if isinstance(proc_or_pid, subprocess.Popen):
            try:
                proc_or_pid.wait(timeout=graceful_timeout_s)
                return
            except subprocess.TimeoutExpired:
                proc_or_pid.kill()
                proc_or_pid.wait(timeout=2.0)
        return

    # Windows path
    if isinstance(proc_or_pid, subprocess.Popen):
        if proc_or_pid.poll() is None:
            try:
                send_ctrl_break_or_sigint(proc_or_pid)
                proc_or_pid.wait(timeout=graceful_timeout_s)
                return
            except (OSError, subprocess.TimeoutExpired):
                pass
    if isinstance(job_handle, SupervisorJob):
        job_handle.terminate(1)
    elif isinstance(job_handle, int) and job_handle:
        _kernel32.TerminateJobObject(wintypes.HANDLE(job_handle), 1)

    if isinstance(proc_or_pid, int):
        if is_pid_alive(proc_or_pid):
            h = _kernel32.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, proc_or_pid)
            if h:
                try:
                    _kernel32.TerminateProcess(h, 1)
                    _kernel32.WaitForSingleObject(h, 2000)
                finally:
                    _kernel32.CloseHandle(h)
    elif isinstance(proc_or_pid, subprocess.Popen):
        if proc_or_pid.poll() is None:
            proc_or_pid.kill()
            try:
                proc_or_pid.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
    else:
        if proc_or_pid.returncode is None:
            try:
                proc_or_pid.kill()
            except ProcessLookupError:
                pass

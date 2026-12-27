"""Windows 11 stdlib-ctypes process custody, Nested Job Objects, and anonymous pipe helpers.

Linux code paths must never invoke these primitives; every Win32 API call uses
private ``WinDLL(..., use_last_error=True)`` instances with explicit
``argtypes``/``restype`` and fail-closed handle ownership.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
import uuid
import winreg
from pathlib import Path
from typing import Any

from core.platform.fs import file_identity, is_reparse_point, open_nofollow

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _WAIT_OBJECT_0 = 0x00000000
    _WAIT_TIMEOUT = 0x00000102
    _STILL_ACTIVE = 259

    _CREATE_SUSPENDED = 0x00000004
    _CREATE_NEW_PROCESS_GROUP = 0x00000200
    _CREATE_UNICODE_ENVIRONMENT = 0x00000400
    _CREATE_NO_WINDOW = 0x08000000
    _EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    _STARTF_USESTDHANDLES = 0x00000100
    _HANDLE_FLAG_INHERIT = 0x00000001
    _DUPLICATE_SAME_ACCESS = 0x00000002

    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_SET_INFORMATION = 0x0200
    _PROCESS_QUERY_INFORMATION = 0x0400
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000

    _PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
    _PROC_THREAD_ATTRIBUTE_MITIGATION_POLICY = 0x00020007
    _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
    _SE_GROUP_ENABLED = 0x00000004

    _MITIGATION_EXTENSION_POINT_DISABLE_ALWAYS_ON = 0x00000001 << 32
    _MITIGATION_FONT_DISABLE_ALWAYS_ON = 0x00000001 << 48
    _APPCONTAINER_MITIGATIONS = (
        _MITIGATION_EXTENSION_POINT_DISABLE_ALWAYS_ON | _MITIGATION_FONT_DISABLE_ALWAYS_ON
    )

    _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
    _JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
    _JOB_OBJECT_BASIC_UI_RESTRICTIONS = 4
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

    _JOB_OBJECT_LIMIT_PROCESS_TIME = 0x00000002
    _JOB_OBJECT_LIMIT_JOB_TIME = 0x00000004
    _JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    _JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    _JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
    _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_UILIMIT_ALL = 0x000003FF

    _FILE_TYPE_DISK = 0x0001
    _FILE_TYPE_PIPE = 0x0003

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Sid", ctypes.c_void_p),
            ("Attributes", wintypes.DWORD),
        ]

    class _SECURITY_CAPABILITIES(ctypes.Structure):
        _fields_ = [
            ("AppContainerSid", ctypes.c_void_p),
            ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
            ("CapabilityCount", wintypes.DWORD),
            ("Reserved", wintypes.DWORD),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_ubyte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("StartupInfo", _STARTUPINFOW),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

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

    class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    class _JOBOBJECT_BASIC_UI_RESTRICTIONS(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    # kernel32 bindings
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.GetCurrentProcessId.argtypes = []
    _kernel32.GetCurrentProcessId.restype = wintypes.DWORD
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.DuplicateHandle.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    _kernel32.DuplicateHandle.restype = wintypes.BOOL
    _kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _kernel32.SetHandleInformation.restype = wintypes.BOOL
    _kernel32.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetHandleInformation.restype = wintypes.BOOL
    _kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    _kernel32.GetFileType.restype = wintypes.DWORD
    _kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    _kernel32.CreatePipe.restype = wintypes.BOOL
    _kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.PeekNamedPipe.restype = wintypes.BOOL
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _kernel32.CancelIoEx.restype = wintypes.BOOL
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    _kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    _kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    _kernel32.DeleteProcThreadAttributeList.restype = None
    _kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    _kernel32.CreateProcessW.restype = wintypes.BOOL
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
    _kernel32.GetProcessId.restype = wintypes.DWORD
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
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
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.IsProcessInJob.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.BOOL),
    ]
    _kernel32.IsProcessInJob.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.GetProcessAffinityMask.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.GetProcessAffinityMask.restype = wintypes.BOOL
    _kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    _kernel32.SetProcessAffinityMask.restype = wintypes.BOOL
    _kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    _kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    _kernel32.K32GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    _kernel32.GetTickCount64.argtypes = []
    _kernel32.GetTickCount64.restype = ctypes.c_uint64
    _kernel32.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(wintypes.FILETIME)]
    _kernel32.GetSystemTimeAsFileTime.restype = None

    _ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtSuspendProcess.restype = ctypes.c_long
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long


_BOOT_ID_CACHE: str | None = None


def close_handle(handle: int | None) -> None:
    if not IS_WINDOWS or handle is None or handle == 0:
        return
    if handle == _INVALID_HANDLE_VALUE:
        return
    _kernel32.CloseHandle(wintypes.HANDLE(handle))


def create_anonymous_pipe(
    *, inherit_read: bool = False, inherit_write: bool = False
) -> tuple[int, int]:
    if not IS_WINDOWS:
        raise RuntimeError("create_anonymous_pipe is Windows-only")
    sa = _SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = None
    sa.bInheritHandle = False
    r_h = wintypes.HANDLE()
    w_h = wintypes.HANDLE()
    if not _kernel32.CreatePipe(ctypes.byref(r_h), ctypes.byref(w_h), ctypes.byref(sa), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    rh, wh = int(r_h.value), int(w_h.value)
    try:
        if inherit_read and not _kernel32.SetHandleInformation(
            wintypes.HANDLE(rh), _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if inherit_write and not _kernel32.SetHandleInformation(
            wintypes.HANDLE(wh), _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return rh, wh
    except BaseException:
        close_handle(rh)
        close_handle(wh)
        raise


def open_nul_handle(*, write: bool, inherit: bool = True) -> int:
    if not IS_WINDOWS:
        raise RuntimeError("open_nul_handle is Windows-only")
    sa = _SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = None
    sa.bInheritHandle = bool(inherit)
    access = 0x40000000 if write else 0x80000000
    h = _kernel32.CreateFileW("NUL", access, 0x00000007, ctypes.byref(sa), 3, 0, None)
    if h == _INVALID_HANDLE_VALUE or h is None:
        raise ctypes.WinError(ctypes.get_last_error())
    return int(h)


def duplicate_fd_to_handle(fd: int, *, inherit: bool = True) -> int:
    if not IS_WINDOWS:
        raise RuntimeError("duplicate_fd_to_handle is Windows-only")
    src = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    cur = _kernel32.GetCurrentProcess()
    dst = wintypes.HANDLE()
    if not _kernel32.DuplicateHandle(
        cur, src, cur, ctypes.byref(dst), 0, bool(inherit), _DUPLICATE_SAME_ACCESS
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(dst.value)


def duplicate_handle(handle: int, *, inherit: bool = False) -> int:
    if not IS_WINDOWS:
        raise RuntimeError("duplicate_handle is Windows-only")
    cur = _kernel32.GetCurrentProcess()
    dst = wintypes.HANDLE()
    if not _kernel32.DuplicateHandle(
        cur,
        wintypes.HANDLE(handle),
        cur,
        ctypes.byref(dst),
        0,
        bool(inherit),
        _DUPLICATE_SAME_ACCESS,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(dst.value)


def handle_file_type(handle: int) -> int:
    if not IS_WINDOWS:
        return 0
    return int(_kernel32.GetFileType(wintypes.HANDLE(handle)))


def pipe_available_bytes(handle: int) -> int:
    if not IS_WINDOWS:
        return 0
    avail = wintypes.DWORD(0)
    if not _kernel32.PeekNamedPipe(
        wintypes.HANDLE(handle), None, 0, None, ctypes.byref(avail), None
    ):
        err = ctypes.get_last_error()
        raise ctypes.WinError(err)
    return int(avail.value)


def read_handle(handle: int, size: int) -> bytes:
    if not IS_WINDOWS:
        raise RuntimeError("read_handle is Windows-only")
    buf = ctypes.create_string_buffer(size)
    nread = wintypes.DWORD(0)
    ok = _kernel32.ReadFile(wintypes.HANDLE(handle), buf, size, ctypes.byref(nread), None)
    if not ok:
        err = ctypes.get_last_error()
        if err == 109:  # ERROR_BROKEN_PIPE -> EOF
            return b""
        raise ctypes.WinError(err)
    return buf.raw[: nread.value]


def cancel_io_handle(handle: int | None) -> None:
    if IS_WINDOWS and handle:
        _kernel32.CancelIoEx(wintypes.HANDLE(handle), None)


def write_handle_all(handle: int, data: bytes) -> None:
    if not IS_WINDOWS:
        raise RuntimeError("write_handle_all is Windows-only")
    view = memoryview(data)
    offset = 0
    while offset < len(data):
        chunk = bytes(view[offset : offset + 65536])
        buf = ctypes.create_string_buffer(chunk, len(chunk))
        written = wintypes.DWORD(0)
        if not _kernel32.WriteFile(
            wintypes.HANDLE(handle), buf, len(chunk), ctypes.byref(written), None
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if written.value == 0:
            raise OSError("Short write on Windows handle")
        offset += int(written.value)


def create_job_object(
    *,
    kill_on_close: bool = True,
    memory_bytes: int | None = None,
    cpu_time_100ns: int | None = None,
    active_process_limit: int | None = None,
    ui_limit_all: bool = False,
) -> int:
    if not IS_WINDOWS:
        raise RuntimeError("create_job_object is Windows-only")
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        if kill_on_close:
            flags |= _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if memory_bytes is not None:
            flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY | _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            info.ProcessMemoryLimit = int(memory_bytes)
            info.JobMemoryLimit = int(memory_bytes)
        if cpu_time_100ns is not None:
            flags |= _JOB_OBJECT_LIMIT_JOB_TIME | _JOB_OBJECT_LIMIT_PROCESS_TIME
            info.BasicLimitInformation.PerProcessUserTimeLimit = int(cpu_time_100ns)
            info.BasicLimitInformation.PerJobUserTimeLimit = int(cpu_time_100ns)
        if active_process_limit is not None:
            flags |= _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            info.BasicLimitInformation.ActiveProcessLimit = int(active_process_limit)
        info.BasicLimitInformation.LimitFlags = flags
        if not _kernel32.SetInformationJobObject(
            job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if ui_limit_all:
            ui = _JOBOBJECT_BASIC_UI_RESTRICTIONS(UIRestrictionsClass=_JOB_OBJECT_UILIMIT_ALL)
            if not _kernel32.SetInformationJobObject(
                job, _JOB_OBJECT_BASIC_UI_RESTRICTIONS, ctypes.byref(ui), ctypes.sizeof(ui)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        return int(job)
    except BaseException:
        _kernel32.CloseHandle(job)
        raise


def assign_process_to_job(job_handle: int, process_handle: int) -> None:
    if not IS_WINDOWS:
        return
    if not _kernel32.AssignProcessToJobObject(
        wintypes.HANDLE(job_handle), wintypes.HANDLE(process_handle)
    ):
        raise ctypes.WinError(ctypes.get_last_error())


def is_process_in_job(process_handle: int, job_handle: int) -> bool:
    if not IS_WINDOWS:
        return False
    res = wintypes.BOOL(False)
    if not _kernel32.IsProcessInJob(
        wintypes.HANDLE(process_handle), wintypes.HANDLE(job_handle), ctypes.byref(res)
    ):
        return False
    return bool(res.value)


def terminate_job(job_handle: int, exit_code: int = 1) -> bool:
    if not IS_WINDOWS or not job_handle:
        return False
    return bool(_kernel32.TerminateJobObject(wintypes.HANDLE(job_handle), exit_code))


def query_job_accounting(job_handle: int) -> tuple[int, int]:
    """Return ``(usage_usec, active_processes)`` for ``job_handle``."""
    if not IS_WINDOWS:
        raise RuntimeError("query_job_accounting is Windows-only")
    acct = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
    if not _kernel32.QueryInformationJobObject(
        wintypes.HANDLE(job_handle),
        _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
        ctypes.byref(acct),
        ctypes.sizeof(acct),
        None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    total_100ns = max(0, int(acct.TotalUserTime) + int(acct.TotalKernelTime))
    return total_100ns // 10, int(acct.ActiveProcesses)


def query_job_pids(job_handle: int) -> list[int]:
    """Return current active PIDs inside ``job_handle``."""
    if not IS_WINDOWS or not job_handle:
        return []
    capacity = 64
    while True:

        class _PID_LIST(ctypes.Structure):
            _fields_ = [
                ("NumberOfAssignedProcesses", wintypes.DWORD),
                ("NumberOfProcessIdsInList", wintypes.DWORD),
                ("ProcessIdList", ctypes.c_size_t * capacity),
            ]

        buf = _PID_LIST()
        ok = _kernel32.QueryInformationJobObject(
            wintypes.HANDLE(job_handle),
            _JOB_OBJECT_BASIC_PROCESS_ID_LIST,
            ctypes.byref(buf),
            ctypes.sizeof(buf),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err == 234 and capacity < 4096:  # ERROR_MORE_DATA
                capacity *= 2
                continue
            return []
        count = min(int(buf.NumberOfProcessIdsInList), capacity)
        return [int(buf.ProcessIdList[i]) for i in range(count) if buf.ProcessIdList[i]]


def suspend_job_processes(job_handle: int) -> None:
    if not IS_WINDOWS:
        return
    for pid in query_job_pids(job_handle):
        h = _kernel32.OpenProcess(0x0800 | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            if is_process_in_job(int(h), job_handle):
                st = _ntdll.NtSuspendProcess(h)
                if st < 0:
                    raise OSError(f"NtSuspendProcess failed: {st:#x}")
        finally:
            _kernel32.CloseHandle(h)


def resume_job_processes(job_handle: int) -> None:
    if not IS_WINDOWS:
        return
    for pid in query_job_pids(job_handle):
        h = _kernel32.OpenProcess(0x0800 | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            if is_process_in_job(int(h), job_handle):
                st = _ntdll.NtResumeProcess(h)
                if st < 0:
                    raise OSError(f"NtResumeProcess failed: {st:#x}")
        finally:
            _kernel32.CloseHandle(h)


def open_process_handle(pid: int, *, terminate: bool = False) -> int | None:
    if not IS_WINDOWS or type(pid) is not int or pid <= 0:
        return None
    access = _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE
    if terminate:
        access |= _PROCESS_TERMINATE
    h = _kernel32.OpenProcess(access, False, pid)
    if not h:
        return None
    return int(h)


def verify_process_handle(
    process_handle: int,
    *,
    expected_pid: int | None = None,
    expected_creation_time: int | None = None,
) -> tuple[int, int, str] | None:
    """Verify live process handle; returns ``(pid, creation_time_100ns, exe_path)`` or None."""
    if not IS_WINDOWS or not process_handle:
        return None
    h = wintypes.HANDLE(process_handle)
    if _kernel32.WaitForSingleObject(h, 0) != _WAIT_TIMEOUT:
        return None
    code = wintypes.DWORD(0)
    if not _kernel32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
        return None
    pid = int(_kernel32.GetProcessId(h))
    if pid <= 0 or (expected_pid is not None and pid != expected_pid):
        return None
    c = wintypes.FILETIME()
    e = wintypes.FILETIME()
    k = wintypes.FILETIME()
    u = wintypes.FILETIME()
    if not _kernel32.GetProcessTimes(
        h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)
    ):
        return None
    creation_time = (int(c.dwHighDateTime) << 32) | int(c.dwLowDateTime)
    if expected_creation_time is not None and creation_time != expected_creation_time:
        return None
    buf_len = wintypes.DWORD(1024)
    buf = ctypes.create_unicode_buffer(buf_len.value)
    if not _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(buf_len)):
        return None
    return pid, creation_time, buf.value


def wait_process_handle(process_handle: int, timeout_ms: int = 0) -> int | None:
    if not IS_WINDOWS or not process_handle:
        return None
    h = wintypes.HANDLE(process_handle)
    rc = _kernel32.WaitForSingleObject(h, max(0, int(timeout_ms)))
    if rc != _WAIT_OBJECT_0:
        return None
    code = wintypes.DWORD(0)
    if _kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
        return int(code.value)
    return 1


def terminate_process_handle(process_handle: int, exit_code: int = 1) -> bool:
    if not IS_WINDOWS or not process_handle:
        return False
    return bool(_kernel32.TerminateProcess(wintypes.HANDLE(process_handle), exit_code))


def resume_and_close_thread(thread_handle: int) -> None:
    if not IS_WINDOWS or not thread_handle:
        return
    h = wintypes.HANDLE(thread_handle)
    try:
        rc = _kernel32.ResumeThread(h)
        if rc == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _kernel32.CloseHandle(h)


def process_rss_bytes(process_handle: int) -> int | None:
    if not IS_WINDOWS or not process_handle:
        return None
    pmc = _PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(pmc)
    if not _kernel32.K32GetProcessMemoryInfo(
        wintypes.HANDLE(process_handle), ctypes.byref(pmc), pmc.cb
    ):
        return None
    return int(pmc.WorkingSetSize)


def mem_available_bytes() -> int | None:
    if not IS_WINDOWS:
        return None
    ms = _MEMORYSTATUSEX()
    ms.dwLength = ctypes.sizeof(ms)
    if not _kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
        return None
    return int(ms.ullAvailPhys)


def boot_id_and_uptime_ns() -> tuple[str, int]:
    """Return deterministic 32-hex boot_id and monotonic uptime in nanoseconds."""
    if not IS_WINDOWS:
        raise RuntimeError("boot_id_and_uptime_ns is Windows-only")
    uptime_ms = int(_kernel32.GetTickCount64())
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE is None:
        machine_guid = ""
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography"
            ) as key:
                machine_guid, _ = winreg.QueryValueEx(key, "MachineGuid")
        except OSError:
            machine_guid = str(uuid.getnode())
        ft = wintypes.FILETIME()
        _kernel32.GetSystemTimeAsFileTime(ctypes.byref(ft))
        now_100ns = (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)
        boot_epoch_sec = max(0, (now_100ns - uptime_ms * 10_000) // 10_000_000)
        _BOOT_ID_CACHE = hashlib.sha256(f"{machine_guid}:{boot_epoch_sec}".encode()).hexdigest()[
            :32
        ]
    return _BOOT_ID_CACHE, uptime_ms * 1_000_000


def verify_executable_sha256(
    exe_path: str | Path, expected_bytes: int, expected_sha256: str
) -> tuple[Any, ...]:
    """Open executable with no-follow, verify size & SHA-256, return file_identity."""
    if not IS_WINDOWS:
        raise RuntimeError("verify_executable_sha256 is Windows-only")
    p = Path(exe_path)
    if is_reparse_point(p):
        raise ValueError("Native executable must not be a reparse point")
    fd = open_nofollow(p, os.O_RDONLY, share_for_replace=True)
    try:
        before_stat = os.fstat(fd)
        before_id = file_identity(fd)
        if before_stat.st_size != expected_bytes:
            raise ValueError("Native executable size mismatch")
        digest = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1024 * 1024):
            total += len(chunk)
            if total > expected_bytes:
                raise ValueError("Native executable grew while hashing")
            digest.update(chunk)
        if total != expected_bytes or digest.hexdigest() != expected_sha256:
            raise ValueError("Native executable digest mismatch")
        if file_identity(fd) != before_id or os.fstat(fd).st_size != expected_bytes:
            raise ValueError("Native executable changed during verification")
        return before_id
    finally:
        os.close(fd)


def set_process_affinity_count(cpu_count: int) -> None:
    """Pin current process affinity to the first ``cpu_count`` logical CPUs."""
    if not IS_WINDOWS:
        return
    proc_mask = ctypes.c_size_t(0)
    sys_mask = ctypes.c_size_t(0)
    cur = _kernel32.GetCurrentProcess()
    if not _kernel32.GetProcessAffinityMask(cur, ctypes.byref(proc_mask), ctypes.byref(sys_mask)):
        raise ctypes.WinError(ctypes.get_last_error())
    available = int(proc_mask.value)
    chosen = 0
    found = 0
    bit = 1
    while bit <= available and found < cpu_count:
        if available & bit:
            chosen |= bit
            found += 1
        bit <<= 1
    if found < cpu_count or chosen == 0:
        raise ValueError("Insufficient logical CPUs in affinity mask")
    if not _kernel32.SetProcessAffinityMask(cur, chosen):
        raise ctypes.WinError(ctypes.get_last_error())


def spawn_suspended_process(
    argv: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str],
    inherit_handles: tuple[int, ...] = (),
    stdin_handle: int | None = None,
    stdout_handle: int | None = None,
    stderr_handle: int | None = None,
    appcontainer_profile: str | None = None,
    appcontainer_ro_dirs: tuple[Path, ...] = (),
    appcontainer_rw_dirs: tuple[Path, ...] = (),
    appcontainer_ro_files: tuple[Path, ...] = (),
) -> tuple[int, int, int, int]:
    """Create a suspended Windows process with strict HANDLE_LIST and optional AppContainer.

    Returns ``(hProcess, hThread, pid, tid)``. Caller owns ``hProcess`` and
    ``hThread``, must assign Job Objects / verify identity before
    ``resume_and_close_thread(hThread)``.
    """
    if not IS_WINDOWS:
        raise RuntimeError("spawn_suspended_process is Windows-only")
    if not argv:
        raise ValueError("argv must not be empty")
    exe_path = os.path.abspath(argv[0])
    cmdline = subprocess.list2cmdline(argv)

    env_items = []
    for k in sorted(env):
        v = env[k]
        if "\x00" in k or "\x00" in v or "=" in k:
            raise ValueError(f"Invalid environment variable: {k!r}")
        env_items.append(f"{k}={v}")
    env_block = ("\x00".join(env_items) + "\x00\x00" if env_items else "\x00\x00").encode(
        "utf-16-le"
    )
    ebuf = ctypes.create_string_buffer(env_block)

    handle_list: list[int] = list(inherit_handles)
    for h in (stdin_handle, stdout_handle, stderr_handle):
        if h is not None and h not in handle_list:
            handle_list.append(h)

    unique_handles = list(dict.fromkeys(handle_list))
    for h in unique_handles:
        if not _kernel32.SetHandleInformation(
            wintypes.HANDLE(h), _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    use_std = any(h is not None for h in (stdin_handle, stdout_handle, stderr_handle))
    attr_count = 0
    if unique_handles:
        attr_count += 1

    sec_caps = None
    sid_buf = None
    mitigation_val = None
    if appcontainer_profile is not None:
        from core.platform import win32_sandbox as ws
        from core.platform.security import current_user_sid

        sid_bytes = ws._ensure_profile(appcontainer_profile, f"Kinaiya {appcontainer_profile}")
        owner_sid = current_user_sid()
        granted_ro_keys = {
            os.path.normcase(os.path.abspath(p))
            for p in ws._grant_python_runtime(exe_path, sid_bytes, lpac=False)
        }
        for d in appcontainer_ro_dirs:
            norm_d = os.path.normcase(os.path.abspath(d))
            if norm_d in granted_ro_keys:
                continue
            granted_ro_keys.add(norm_d)
            ws._grant_sid_access(
                Path(d), sid_bytes, ws._FILE_RX, is_dir=True, inherit=True, fail_if_unwritable=False
            )
        seen_ro_files: set[str] = set()
        for f in appcontainer_ro_files:
            norm_f = os.path.normcase(os.path.abspath(f))
            if norm_f in seen_ro_files:
                continue
            seen_ro_files.add(norm_f)
            ws._grant_sid_access(
                Path(f),
                sid_bytes,
                ws._FILE_RX,
                is_dir=False,
                inherit=False,
                fail_if_unwritable=False,
            )
        seen_rw_dirs: set[str] = set()
        for d in appcontainer_rw_dirs:
            norm_d = os.path.normcase(os.path.abspath(d))
            if norm_d in seen_rw_dirs:
                continue
            seen_rw_dirs.add(norm_d)
            # Ensure owner ACE also inherits onto child files/dirs created inside
            # the AppContainer (AppContainer dual AccessCheck checks User + AC SID).
            ws._grant_sid_access(
                Path(d),
                owner_sid,
                0x001F01FF,
                is_dir=True,
                inherit=True,
                fail_if_unwritable=True,
            )
            ws._grant_sid_access(
                Path(d),
                sid_bytes,
                ws._FILE_RWX_DELETE_NO_DC,
                is_dir=True,
                inherit=True,
                fail_if_unwritable=True,
            )
        sid_buf = ctypes.create_string_buffer(sid_bytes, len(sid_bytes))
        sec_caps = _SECURITY_CAPABILITIES()
        sec_caps.AppContainerSid = ctypes.cast(sid_buf, ctypes.c_void_p)
        sec_caps.Capabilities = None
        sec_caps.CapabilityCount = 0
        sec_caps.Reserved = 0
        mitigation_val = ctypes.c_uint64(_APPCONTAINER_MITIGATIONS)
        attr_count += 2

    attr_buf = None
    handle_arr = None
    if attr_count > 0:
        attr_size = ctypes.c_size_t(0)
        _kernel32.InitializeProcThreadAttributeList(None, attr_count, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not _kernel32.InitializeProcThreadAttributeList(
            attr_buf, attr_count, 0, ctypes.byref(attr_size)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    proc_info = _PROCESS_INFORMATION()
    try:
        if attr_buf is not None:
            if unique_handles:
                handle_arr = (wintypes.HANDLE * len(unique_handles))(
                    *(wintypes.HANDLE(h) for h in unique_handles)
                )
                if not _kernel32.UpdateProcThreadAttribute(
                    attr_buf,
                    0,
                    _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                    ctypes.cast(handle_arr, ctypes.c_void_p),
                    ctypes.sizeof(handle_arr),
                    None,
                    None,
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
            if sec_caps is not None and mitigation_val is not None:
                if not _kernel32.UpdateProcThreadAttribute(
                    attr_buf,
                    0,
                    _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                    ctypes.cast(ctypes.byref(sec_caps), ctypes.c_void_p),
                    ctypes.sizeof(sec_caps),
                    None,
                    None,
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                if not _kernel32.UpdateProcThreadAttribute(
                    attr_buf,
                    0,
                    _PROC_THREAD_ATTRIBUTE_MITIGATION_POLICY,
                    ctypes.cast(ctypes.byref(mitigation_val), ctypes.c_void_p),
                    ctypes.sizeof(mitigation_val),
                    None,
                    None,
                ):
                    raise ctypes.WinError(ctypes.get_last_error())

        siex = _STARTUPINFOEXW()
        siex.StartupInfo.cb = (
            ctypes.sizeof(_STARTUPINFOEXW) if attr_buf is not None else ctypes.sizeof(_STARTUPINFOW)
        )
        if use_std:
            siex.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            siex.StartupInfo.hStdInput = wintypes.HANDLE(stdin_handle or 0)
            siex.StartupInfo.hStdOutput = wintypes.HANDLE(stdout_handle or 0)
            siex.StartupInfo.hStdError = wintypes.HANDLE(stderr_handle or 0)
        siex.lpAttributeList = (
            ctypes.cast(attr_buf, ctypes.c_void_p) if attr_buf is not None else None
        )

        flags = (
            _CREATE_SUSPENDED
            | _CREATE_NEW_PROCESS_GROUP
            | _CREATE_UNICODE_ENVIRONMENT
            | _CREATE_NO_WINDOW
        )
        if attr_buf is not None:
            flags |= _EXTENDED_STARTUPINFO_PRESENT

        ok = _kernel32.CreateProcessW(
            exe_path,
            ctypes.create_unicode_buffer(cmdline),
            None,
            None,
            bool(unique_handles),
            flags,
            ctypes.cast(ebuf, ctypes.c_void_p),
            str(cwd),
            ctypes.byref(siex),
            ctypes.byref(proc_info),
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        return (
            int(proc_info.hProcess),
            int(proc_info.hThread),
            int(proc_info.dwProcessId),
            int(proc_info.dwThreadId),
        )
    finally:
        if attr_buf is not None:
            _kernel32.DeleteProcThreadAttributeList(attr_buf)

"""Win32 fail-closed sandbox & isolation primitives (stdlib ctypes only).

Implements OS isolation on Windows 11 x64 (Home / Pro / Enterprise) without
Administrator privileges or Hyper-V, using:
- AppContainer / Low Privilege AppContainer (LPAC) tokens
- Win32 Job Objects (KILL_ON_JOB_CLOSE, memory, CPU, active process, UI limits)
- Process Mitigation Policies (CHILD_PROCESS_RESTRICTED, WIN32K_DISABLE,
  EXTENSION_POINT_DISABLE, FONT_DISABLE; omits PROHIBIT_DYNAMIC_CODE for CPython)
- Explicit PROC_THREAD_ATTRIBUTE_HANDLE_LIST handle whitelisting
- Owner-hardened NTFS ACLs + explicit AppContainer/LPAC SID grants and
  ephemeral per-invocation DENY ACEs + non-delete-shared pinned handles

Honest security disclosure: Windows 11 AppContainer/LPAC + Job Objects do not
provide Linux mount namespaces (path virtualization) or seccomp-bpf arbitrary
syscall filtering. Filesystem isolation is enforced by NTFS ACLs and reparse-
point/hardlink checks; network isolation is enforced by capability absence and
Windows Firewall AppContainer loopback isolation.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.platform.fs import (
    UnsafePathError,
    is_reparse_point,
    open_dir_nofollow,
    open_nofollow,
    scandir_dir,
)
from core.platform.locking import LockUnavailable, lock_fd, unlock_fd
from core.platform.security import current_user_sid, ensure_owner_dir, harden_owner_only

IS_WINDOWS = sys.platform == "win32"

_INTERNET_CLIENT_SID = "S-1-15-3-1"
_ALL_APP_PACKAGES_SID = "S-1-15-2-1"
_ALL_RESTRICTED_APP_PACKAGES_SID = "S-1-15-2-2"

_PROFILE_PREFIX = "Kinaiya"
_PURE_PREFIX = f"{_PROFILE_PREFIX}.PureSandbox."
_RO_PREFIX = f"{_PROFILE_PREFIX}.WorkspaceRO."
_RW_PREFIX = f"{_PROFILE_PREFIX}.WorkspaceRW."
_EPHEMERAL_RW_RE = re.compile(r"^Kinaiya\.WorkspaceRW\.[0-9a-zA-Z_-]+\.[0-9a-f]{12}$")
_EPHEMERAL_RW_CI_RE = re.compile(_EPHEMERAL_RW_RE.pattern, re.IGNORECASE)
_EPHEMERAL_PROBE_CI_RE = re.compile(r"^Kinaiya\.PreflightProbe\.[0-9a-f]{12}$", re.IGNORECASE)
_AC_MAPPINGS_SUBKEY = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppContainer\Mappings"
_ACTIVE_EPHEMERAL_LOCK = threading.Lock()
_ACTIVE_EPHEMERAL_PROFILES: set[str] = set()
_ACL_PROCESS_LOCK = threading.RLock()


class Win32SandboxError(RuntimeError):
    """Base error for Win32 sandbox failures."""


class SandboxUnavailableError(Win32SandboxError):
    """Win32 AppContainer / Job / shell isolation cannot be established."""


class SandboxPolicyError(PermissionError):
    """Fail-closed policy denial inside Win32 sandbox setup."""


class SandboxExecutionError(Win32SandboxError):
    """Sandboxed child failed (timeout, cancel, output cap, or exit error)."""


class SandboxTimeoutError(SandboxExecutionError):
    """Sandboxed child exceeded wall-clock timeout."""


class SandboxCancelledError(SandboxExecutionError):
    """Sandboxed child was cancelled via cancel_event."""


class SandboxOutputExceededError(SandboxExecutionError):
    """Sandboxed child exceeded output byte cap."""


if IS_WINDOWS:
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _userenv = ctypes.WinDLL("userenv", use_last_error=True)
    _firewallapi = ctypes.WinDLL("firewallapi", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _WAIT_TIMEOUT = 0x00000102
    _WAIT_OBJECT_0 = 0x00000000
    _ERROR_ALREADY_EXISTS = 183
    _ERROR_ACCESS_DENIED = 5
    _ERROR_NOT_FOUND = 1168
    _HRESULT_ALREADY_EXISTS = -2147024713  # 0x800700B7

    # Token & Security constants
    _SE_FILE_OBJECT = 1
    _DACL_SECURITY_INFORMATION = 0x00000004
    _PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
    _UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
    _SE_DACL_PROTECTED = 0x1000
    _ACL_REVISION = 2
    _ACL_SIZE_INFORMATION = 2
    _ACCESS_ALLOWED_ACE_TYPE = 0
    _ACCESS_DENIED_ACE_TYPE = 1
    _INHERITED_ACE = 0x10
    _OBJECT_INHERIT_ACE = 0x01
    _CONTAINER_INHERIT_ACE = 0x02

    _READ_CONTROL = 0x00020000
    _WRITE_DAC = 0x00040000
    _DELETE = 0x00010000
    _SYNCHRONIZE = 0x00100000
    _FILE_READ_ATTRIBUTES = 0x0080
    _FILE_WRITE_DATA = 0x0002
    _FILE_APPEND_DATA = 0x0004
    _FILE_WRITE_EA = 0x0010
    _FILE_DELETE_CHILD = 0x0040
    _FILE_WRITE_ATTRIBUTES = 0x0100
    _FILE_GENERIC_READ = 0x00120089
    _FILE_GENERIC_WRITE = 0x00120116
    _FILE_GENERIC_EXECUTE = 0x001200A0
    _FILE_RX = _FILE_GENERIC_READ | _FILE_GENERIC_EXECUTE
    _FILE_RWX_NO_DELETE_CHILD = _FILE_GENERIC_READ | _FILE_GENERIC_WRITE | _FILE_GENERIC_EXECUTE
    _FILE_RWX_DELETE_NO_DC = _FILE_RWX_NO_DELETE_CHILD | _DELETE
    _FILE_DENY_WRITE_DELETE = (
        _FILE_WRITE_DATA
        | _FILE_APPEND_DATA
        | _FILE_WRITE_EA
        | _FILE_WRITE_ATTRIBUTES
        | _DELETE
        | _FILE_DELETE_CHILD
    )

    _GENERIC_READ = 0x80000000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _FILE_SHARE_ALL = _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_ATTRIBUTE_DIRECTORY = 0x0010
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

    # Process & Job constants
    _STARTF_USESTDHANDLES = 0x00000100
    _CREATE_SUSPENDED = 0x00000004
    _CREATE_NEW_PROCESS_GROUP = 0x00000200
    _CREATE_UNICODE_ENVIRONMENT = 0x00000400
    _CREATE_NO_WINDOW = 0x08000000
    _EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    _HANDLE_FLAG_INHERIT = 0x00000001

    _PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
    _PROC_THREAD_ATTRIBUTE_MITIGATION_POLICY = 0x00020007
    _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
    _PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY = 0x0002000E
    _PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY = 0x0002000F

    _PROCESS_CREATION_CHILD_PROCESS_RESTRICTED = 0x01
    _PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT = 0x01

    _MITIGATION_WIN32K_SYSTEM_CALL_DISABLE_ALWAYS_ON = 0x00000001 << 28
    _MITIGATION_EXTENSION_POINT_DISABLE_ALWAYS_ON = 0x00000001 << 32
    _MITIGATION_FONT_DISABLE_ALWAYS_ON = 0x00000001 << 48

    _PURE_MITIGATIONS = (
        _MITIGATION_WIN32K_SYSTEM_CALL_DISABLE_ALWAYS_ON
        | _MITIGATION_EXTENSION_POINT_DISABLE_ALWAYS_ON
        | _MITIGATION_FONT_DISABLE_ALWAYS_ON
    )
    _SHELL_MITIGATIONS = (
        _MITIGATION_EXTENSION_POINT_DISABLE_ALWAYS_ON | _MITIGATION_FONT_DISABLE_ALWAYS_ON
    )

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

    _SE_GROUP_ENABLED = 0x00000004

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

    class _JOBOBJECT_BASIC_UI_RESTRICTIONS(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

    class _ACL_SIZE_INFORMATION_STRUCT(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
        ]

    class _ACCESS_ACE(ctypes.Structure):
        _fields_ = [
            ("Header", _ACE_HEADER),
            ("Mask", wintypes.DWORD),
            ("SidStart", wintypes.DWORD),
        ]

    class _INET_FIREWALL_AC_CAPABILITIES(ctypes.Structure):
        _fields_ = [
            ("count", wintypes.DWORD),
            ("capabilities", ctypes.c_void_p),
        ]

    class _INET_FIREWALL_AC_BINARIES(ctypes.Structure):
        _fields_ = [
            ("count", wintypes.DWORD),
            ("binaries", ctypes.c_void_p),
        ]

    class _INET_FIREWALL_APP_CONTAINER(ctypes.Structure):
        _fields_ = [
            ("appContainerSid", ctypes.c_void_p),
            ("userSid", ctypes.c_void_p),
            ("appContainerName", wintypes.LPWSTR),
            ("displayName", wintypes.LPWSTR),
            ("description", wintypes.LPWSTR),
            ("capabilities", _INET_FIREWALL_AC_CAPABILITIES),
            ("binaries", _INET_FIREWALL_AC_BINARIES),
            ("workingDirectory", wintypes.LPWSTR),
            ("packageFullName", wintypes.LPWSTR),
        ]

    # kernel32 signatures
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
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL
    _kernel32.GetProcessHeap.argtypes = []
    _kernel32.GetProcessHeap.restype = wintypes.HANDLE
    _kernel32.HeapFree.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
    _kernel32.HeapFree.restype = wintypes.BOOL
    _kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    _kernel32.CreatePipe.restype = wintypes.BOOL
    _kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _kernel32.SetHandleInformation.restype = wintypes.BOOL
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
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    _kernel32.ReleaseMutex.restype = wintypes.BOOL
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

    # advapi32 signatures
    _advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    _advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.FreeSid.argtypes = [ctypes.c_void_p]
    _advapi32.FreeSid.restype = ctypes.c_void_p
    _advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    _advapi32.GetLengthSid.restype = wintypes.DWORD
    _advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _advapi32.EqualSid.restype = wintypes.BOOL
    _advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    _advapi32.InitializeAcl.restype = wintypes.BOOL
    _advapi32.AddAccessAllowedAceEx.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _advapi32.AddAccessAllowedAceEx.restype = wintypes.BOOL
    _advapi32.AddAccessDeniedAceEx.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _advapi32.AddAccessDeniedAceEx.restype = wintypes.BOOL
    _advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    _advapi32.GetAclInformation.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    _advapi32.GetAce.restype = wintypes.BOOL
    _advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetSecurityInfo.restype = wintypes.DWORD
    _advapi32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _advapi32.SetSecurityInfo.restype = wintypes.DWORD
    _advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL

    # userenv signatures
    _userenv.CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.POINTER(_SID_AND_ATTRIBUTES),
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _userenv.CreateAppContainerProfile.restype = ctypes.c_long
    _userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
    _userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
    _userenv.DeleteAppContainerProfile.restype = ctypes.c_long

    # firewallapi signatures
    _firewallapi.NetworkIsolationGetAppContainerConfig.argtypes = [
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _firewallapi.NetworkIsolationGetAppContainerConfig.restype = wintypes.DWORD
    _firewallapi.NetworkIsolationEnumAppContainers.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _firewallapi.NetworkIsolationEnumAppContainers.restype = wintypes.DWORD
    _firewallapi.NetworkIsolationFreeAppContainers.argtypes = [ctypes.c_void_p]
    _firewallapi.NetworkIsolationFreeAppContainers.restype = wintypes.DWORD

    _ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    _ole32.CoTaskMemFree.restype = None


def layout_id_for(layout_root: Path | str | None) -> str:
    """Return deterministic 16-hex layout id or 'default'."""
    if layout_root is None:
        return "default"
    norm = str(Path(os.path.abspath(layout_root))).lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def _is_windowsapps_stub(path: Path) -> bool:
    parts = [p.lower() for p in path.parts]
    if "windowsapps" in parts:
        return True
    return is_reparse_point(path)


def _is_protected_os_dir(path: Path) -> bool:
    """Return True if path resides under Windows OS/Program Files system trees."""
    try:
        resolved = os.path.abspath(str(path)).lower().rstrip("\\/")
    except OSError:
        return True
    roots = []
    for var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        val = os.environ.get(var)
        if val:
            roots.append(os.path.abspath(val).lower().rstrip("\\/"))
    if not roots:
        roots = ["c:\\windows", "c:\\program files", "c:\\program files (x86)", "c:\\programdata"]
    return any(resolved == root or resolved.startswith(root + "\\") for root in roots)


def find_system_python(*, exclude_root: Path | None = None) -> str | None:
    """Locate a real native python.exe outside WindowsApps stubs and reparse points."""
    if not IS_WINDOWS:
        return None
    candidates: list[Path] = []
    base = Path(sys.base_prefix) / "python.exe"
    if base.is_file():
        candidates.append(base)
    exe = Path(sys.executable)
    if exe.is_file():
        candidates.append(exe)
    for found in shutil.which("python") or (), shutil.which("python3") or ():
        if found:
            candidates.append(Path(found))
    seen: set[str] = set()
    excl = os.path.abspath(str(exclude_root)).lower() if exclude_root else None
    for cand in candidates:
        try:
            abs_p = Path(os.path.abspath(cand))
            key = str(abs_p).lower()
            if key in seen:
                continue
            seen.add(key)
            if not abs_p.is_file():
                continue
            if _is_windowsapps_stub(abs_p):
                continue
            if excl and (key == excl or key.startswith(excl + "\\")):
                continue
            return str(abs_p)
        except OSError:
            continue
    return None


def find_windows_shell(*, workspace: Path | None = None) -> str:
    """Prefer trusted pwsh.exe outside workspace/reparse points; fallback to powershell.exe."""
    if not IS_WINDOWS:
        raise SandboxUnavailableError("find_windows_shell is Windows-only")
    ws_norm = os.path.abspath(str(workspace)).lower() if workspace else None
    pwsh_candidates: list[Path] = []
    which_pwsh = shutil.which("pwsh.exe") or shutil.which("pwsh")
    if which_pwsh:
        pwsh_candidates.append(Path(which_pwsh))
    for env_var in ("ProgramFiles", "ProgramW6432"):
        pf = os.environ.get(env_var)
        if pf:
            pwsh_candidates.append(Path(pf) / "PowerShell" / "7" / "pwsh.exe")
    for cand in pwsh_candidates:
        try:
            abs_p = Path(os.path.abspath(cand))
            low = str(abs_p).lower()
            if ws_norm and (low == ws_norm or low.startswith(ws_norm + "\\")):
                continue
            if abs_p.is_file() and not _is_windowsapps_stub(abs_p):
                return str(abs_p)
        except OSError:
            continue
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    ps_exe = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if ps_exe.is_file() and not is_reparse_point(ps_exe):
        return str(ps_exe)
    raise SandboxUnavailableError("Neither pwsh.exe nor System32 powershell.exe is available")


def encode_powershell_command(
    command: str, *, shell_exe: str | None = None, cwd: Path | str | None = None
) -> list[str]:
    """Build non-interactive PowerShell invocation using UTF-16LE -EncodedCommand."""
    exe = shell_exe or find_windows_shell()
    script = f"$ProgressPreference = 'SilentlyContinue'; {command}"
    if cwd is not None:
        escaped = str(cwd).replace("'", "''")
        script = (
            "$ProgressPreference = 'SilentlyContinue'; "
            f"[System.IO.Directory]::SetCurrentDirectory('{escaped}'); "
            f"$null = New-PSDrive -Name 'KinaiyaWS' -PSProvider FileSystem -Root '{escaped}'; "
            "Set-Location -LiteralPath 'KinaiyaWS:\\'; "
            f"{command}"
        )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        exe,
        "-NoProfile",
        "-NonInteractive",
        "-OutputFormat",
        "Text",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]


if IS_WINDOWS:

    def _sddl_to_sid_bytes(sddl: str) -> bytes:
        ptr = ctypes.c_void_p()
        if not _advapi32.ConvertStringSidToSidW(sddl, ctypes.byref(ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            length = _advapi32.GetLengthSid(ptr)
            return ctypes.string_at(ptr, length)
        finally:
            _kernel32.LocalFree(ptr)

    def _ensure_profile(name: str, description: str) -> bytes:
        sid_ptr = ctypes.c_void_p()
        hr = _userenv.CreateAppContainerProfile(
            name,
            name,
            description,
            None,
            0,
            ctypes.byref(sid_ptr),
        )
        if hr == 0 and sid_ptr.value:
            try:
                length = _advapi32.GetLengthSid(sid_ptr)
                return ctypes.string_at(sid_ptr, length)
            finally:
                _advapi32.FreeSid(sid_ptr)
        if hr == _HRESULT_ALREADY_EXISTS or (hr & 0xFFFF) == _ERROR_ALREADY_EXISTS:
            sid_ptr2 = ctypes.c_void_p()
            hr2 = _userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid_ptr2))
            if hr2 != 0 or not sid_ptr2.value:
                raise SandboxUnavailableError(
                    f"DeriveAppContainerSidFromAppContainerName({name}) failed: hr={hr2:#x}"
                )
            try:
                length = _advapi32.GetLengthSid(sid_ptr2)
                return ctypes.string_at(sid_ptr2, length)
            finally:
                _advapi32.FreeSid(sid_ptr2)
        raise SandboxUnavailableError(f"CreateAppContainerProfile({name}) failed: hr={hr:#x}")

    def _derive_profile_sid(name: str) -> bytes | None:
        sid_ptr = ctypes.c_void_p()
        hr = _userenv.DeriveAppContainerSidFromAppContainerName(name, ctypes.byref(sid_ptr))
        if hr != 0 or not sid_ptr.value:
            return None
        try:
            length = _advapi32.GetLengthSid(sid_ptr)
            return ctypes.string_at(sid_ptr, length)
        finally:
            _advapi32.FreeSid(sid_ptr)

    def _delete_profile_quiet(name: str) -> None:
        try:
            _userenv.DeleteAppContainerProfile(name)
        except Exception:
            pass

    def _sid_equal_bytes(ptr: int | ctypes.c_void_p, raw: bytes) -> bool:
        buf = ctypes.create_string_buffer(raw, len(raw))
        return bool(_advapi32.EqualSid(ptr, ctypes.byref(buf)))

    def _sid_to_str(sid_bytes: bytes) -> str:
        buf = ctypes.create_string_buffer(sid_bytes, len(sid_bytes))
        pstr = wintypes.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(ctypes.byref(buf), ctypes.byref(pstr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(pstr.value)
        finally:
            _kernel32.LocalFree(pstr)

    def _lease_root() -> Path:
        base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        root = Path(os.path.abspath(base)) / "Kinaiya" / "cache" / "ac_leases"
        try:
            ensure_owner_dir(root, inherit_children=False)
            return root
        except OSError:
            fallback = Path(os.path.abspath(tempfile.gettempdir())) / "kinaiya-ac-leases"
            ensure_owner_dir(fallback, inherit_children=False)
            return fallback

    @contextmanager
    def _acl_lock(path: Path):
        """Serialize DACL read-modify-write across both threads and processes."""
        norm = os.path.abspath(str(path)).lower()
        digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]
        mutex_name = f"Local\\KinaiyaACL_{digest}"
        with _ACL_PROCESS_LOCK:
            mutex = _kernel32.CreateMutexW(None, False, mutex_name)
            if not mutex:
                raise ctypes.WinError(ctypes.get_last_error())
            acquired = False
            try:
                rc = _kernel32.WaitForSingleObject(mutex, 0xFFFFFFFF)
                if rc not in (0, 0x00000080):  # WAIT_OBJECT_0 or WAIT_ABANDONED
                    raise ctypes.WinError(ctypes.get_last_error())
                acquired = True
                yield
            finally:
                if acquired:
                    _kernel32.ReleaseMutex(mutex)
                _kernel32.CloseHandle(mutex)

    def _open_acl_handle(path: Path, *, is_dir: bool, write_dac: bool) -> wintypes.HANDLE | None:
        access = _READ_CONTROL | _FILE_READ_ATTRIBUTES
        if write_dac:
            access |= _WRITE_DAC
        flags = _FILE_FLAG_OPEN_REPARSE_POINT | (_FILE_FLAG_BACKUP_SEMANTICS if is_dir else 0)
        handle = _kernel32.CreateFileW(
            str(path), access, _FILE_SHARE_ALL, None, _OPEN_EXISTING, flags, None
        )
        if handle == _INVALID_HANDLE_VALUE or handle is None:
            return None
        return handle

    def _read_dacl_aces(
        handle: wintypes.HANDLE,
    ) -> tuple[bool, list[tuple[int, int, int, bytes]]]:
        """Return (is_protected, [(ace_type, ace_flags, mask, sid_bytes), ...])."""
        dacl = ctypes.c_void_p()
        sd = ctypes.c_void_p()
        rc = _advapi32.GetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _DACL_SECURITY_INFORMATION,
            None,
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        if rc != 0:
            raise ctypes.WinError(rc)
        try:
            control = wintypes.WORD(0)
            rev = wintypes.DWORD(0)
            if not _advapi32.GetSecurityDescriptorControl(
                sd, ctypes.byref(control), ctypes.byref(rev)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            is_protected = bool(control.value & _SE_DACL_PROTECTED)
            aces: list[tuple[int, int, int, bytes]] = []
            if dacl.value:
                size_info = _ACL_SIZE_INFORMATION_STRUCT()
                if not _advapi32.GetAclInformation(
                    dacl, ctypes.byref(size_info), ctypes.sizeof(size_info), _ACL_SIZE_INFORMATION
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                for idx in range(size_info.AceCount):
                    ace_ptr = ctypes.c_void_p()
                    if not _advapi32.GetAce(dacl, idx, ctypes.byref(ace_ptr)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    ace = ctypes.cast(ace_ptr, ctypes.POINTER(_ACCESS_ACE)).contents
                    sid_ptr = ctypes.c_void_p(ace_ptr.value + 8)
                    sid_len = _advapi32.GetLengthSid(sid_ptr)
                    sid_raw = ctypes.string_at(sid_ptr, sid_len)
                    aces.append(
                        (int(ace.Header.AceType), int(ace.Header.AceFlags), int(ace.Mask), sid_raw)
                    )
            return is_protected, aces
        finally:
            if sd.value:
                _kernel32.LocalFree(sd)

    def _write_dacl_aces(
        handle: wintypes.HANDLE,
        is_protected: bool,
        aces: list[tuple[int, int, int, bytes]],
        *,
        propagate_path: Path | None = None,
    ) -> None:
        # Canonical order: explicit DENY, explicit ALLOW, inherited DENY, inherited ALLOW
        explicit_deny = [
            a for a in aces if not (a[1] & _INHERITED_ACE) and a[0] == _ACCESS_DENIED_ACE_TYPE
        ]
        explicit_allow = [
            a for a in aces if not (a[1] & _INHERITED_ACE) and a[0] == _ACCESS_ALLOWED_ACE_TYPE
        ]
        ordered = explicit_deny + explicit_allow
        needed = 64 + sum(16 + len(a[3]) for a in ordered)
        acl_buf = ctypes.create_string_buffer(needed)
        if not _advapi32.InitializeAcl(acl_buf, needed, _ACL_REVISION):
            raise ctypes.WinError(ctypes.get_last_error())
        for ace_type, ace_flags, mask, sid_raw in ordered:
            if ace_flags & _INHERITED_ACE:
                continue
            sid_buf = ctypes.create_string_buffer(sid_raw, len(sid_raw))
            if ace_type == _ACCESS_DENIED_ACE_TYPE:
                ok = _advapi32.AddAccessDeniedAceEx(
                    acl_buf, _ACL_REVISION, ace_flags, mask, ctypes.byref(sid_buf)
                )
            else:
                ok = _advapi32.AddAccessAllowedAceEx(
                    acl_buf, _ACL_REVISION, ace_flags, mask, ctypes.byref(sid_buf)
                )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        sec_info = _DACL_SECURITY_INFORMATION | (
            _PROTECTED_DACL_SECURITY_INFORMATION
            if is_protected
            else _UNPROTECTED_DACL_SECURITY_INFORMATION
        )
        if propagate_path is not None:
            rc = _advapi32.SetNamedSecurityInfoW(
                str(propagate_path), _SE_FILE_OBJECT, sec_info, None, None, acl_buf, None
            )
        else:
            rc = _advapi32.SetSecurityInfo(
                handle, _SE_FILE_OBJECT, sec_info, None, None, acl_buf, None
            )
        if rc != 0:
            raise ctypes.WinError(rc)

    def _dacl_has_sid_access(
        aces: list[tuple[int, int, int, bytes]],
        sid_bytes: bytes,
        required_mask: int,
    ) -> bool:
        for ace_type, _flags, mask, raw in aces:
            if ace_type == _ACCESS_ALLOWED_ACE_TYPE and raw == sid_bytes:
                if (mask & required_mask) == required_mask:
                    return True
        return False

    def _children_have_sid_access(path: Path, sid_bytes: bytes, mask: int) -> bool:
        """Spot-check representative existing descendants so non-propagated parent ACEs still propagate."""
        probes: list[Path] = []
        enc = path / "Lib" / "encodings" / "__init__.py"
        if enc.is_file() and not is_reparse_point(enc):
            probes.append(enc)
        else:
            try:
                with os.scandir(path) as it:
                    for entry in it:
                        ep = Path(entry.path)
                        if not is_reparse_point(ep):
                            probes.append(ep)
                            break
            except OSError:
                return True
        for probe in probes:
            ch = _open_acl_handle(probe, is_dir=probe.is_dir(), write_dac=False)
            if ch is None:
                return False
            try:
                _, c_aces = _read_dacl_aces(ch)
                if not _dacl_has_sid_access(c_aces, sid_bytes, mask):
                    return False
            finally:
                _kernel32.CloseHandle(ch)
        return True

    def _grant_sid_access(
        path: Path,
        sid_bytes: bytes,
        mask: int,
        *,
        is_dir: bool,
        inherit: bool = True,
        skip_protected_os: bool = True,
        fail_if_unwritable: bool = False,
    ) -> bool:
        """Grant explicit ALLOW ACE for sid_bytes. Returns True if already present or applied."""
        if is_reparse_point(path):
            raise UnsafePathError(f"Refusing ACL grant on reparse point: {path}")
        if skip_protected_os and _is_protected_os_dir(path):
            # Never mutate %SystemRoot% / Program Files / ProgramData; check existing grants.
            ro_handle = _open_acl_handle(path, is_dir=is_dir, write_dac=False)
            if ro_handle is None:
                return False
            try:
                _, aces = _read_dacl_aces(ro_handle)
                aap = _sddl_to_sid_bytes(_ALL_APP_PACKAGES_SID)
                raap = _sddl_to_sid_bytes(_ALL_RESTRICTED_APP_PACKAGES_SID)
                return (
                    _dacl_has_sid_access(aces, sid_bytes, mask)
                    or _dacl_has_sid_access(aces, aap, mask)
                    or _dacl_has_sid_access(aces, raap, mask)
                )
            finally:
                _kernel32.CloseHandle(ro_handle)

        with _acl_lock(path):
            if is_reparse_point(path):
                raise UnsafePathError(f"Refusing ACL grant on reparse point: {path}")
            ro_handle = _open_acl_handle(path, is_dir=is_dir, write_dac=False)
            if ro_handle is None:
                if fail_if_unwritable:
                    raise SandboxPolicyError(f"Cannot inspect ACL on {path}")
                return False
            try:
                is_protected, aces = _read_dacl_aces(ro_handle)
                desired_flags = (
                    (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE) if (is_dir and inherit) else 0
                )
                for ace_type, flags, ace_mask, raw in aces:
                    if (
                        ace_type == _ACCESS_ALLOWED_ACE_TYPE
                        and raw == sid_bytes
                        and (ace_mask & mask) == mask
                        and (not (is_dir and inherit) or (flags & desired_flags) == desired_flags)
                    ):
                        if not (is_dir and inherit) or _children_have_sid_access(
                            path, sid_bytes, mask
                        ):
                            return True
            finally:
                _kernel32.CloseHandle(ro_handle)

            rw_handle = _open_acl_handle(path, is_dir=is_dir, write_dac=True)
            if rw_handle is None:
                if fail_if_unwritable:
                    raise SandboxPolicyError(f"Missing WRITE_DAC on {path}")
                # Non-user-writable CI Python directory: verify S-1-15-2-2 (or target SID) is present
                ro2 = _open_acl_handle(path, is_dir=is_dir, write_dac=False)
                if ro2 is None:
                    return False
                try:
                    _, aces2 = _read_dacl_aces(ro2)
                    raap = _sddl_to_sid_bytes(_ALL_RESTRICTED_APP_PACKAGES_SID)
                    return _dacl_has_sid_access(aces2, sid_bytes, mask) or _dacl_has_sid_access(
                        aces2, raap, mask
                    )
                finally:
                    _kernel32.CloseHandle(ro2)
            try:
                is_protected, aces = _read_dacl_aces(rw_handle)
                desired_flags = (
                    (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE) if (is_dir and inherit) else 0
                )
                filtered = [
                    a
                    for a in aces
                    if not (
                        not (a[1] & _INHERITED_ACE)
                        and a[0] == _ACCESS_ALLOWED_ACE_TYPE
                        and a[3] == sid_bytes
                    )
                ]
                filtered.append((_ACCESS_ALLOWED_ACE_TYPE, desired_flags, mask, sid_bytes))
                _write_dacl_aces(
                    rw_handle,
                    is_protected,
                    filtered,
                    propagate_path=path if (is_dir and inherit) else None,
                )
                return True
            finally:
                _kernel32.CloseHandle(rw_handle)

    def _target_lease_dir(path: Path) -> Path:
        norm = os.path.abspath(str(path)).lower()
        key = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
        d = _lease_root() / "targets" / key
        ensure_owner_dir(d, inherit_children=False)
        return d

    def _sweep_dead_target_leases(
        lease_dir: Path, *, exclude_name: str | None = None
    ) -> tuple[bool, list[bytes]]:
        """Remove unlocked (dead/crashed) lease files; return (any_live_remaining, dead_sids)."""
        any_live = False
        dead_sids: list[bytes] = []
        for entry in list(lease_dir.iterdir()):
            if not entry.name.endswith(".lease"):
                continue
            if exclude_name and entry.name == exclude_name:
                continue
            try:
                fd = open_nofollow(entry, os.O_RDWR, 0o600)
            except FileNotFoundError:
                continue
            except OSError:
                any_live = True
                continue
            try:
                try:
                    lock_fd(fd, exclusive=True, nonblocking=True)
                except (LockUnavailable, BlockingIOError):
                    any_live = True
                    continue
                try:
                    raw = os.read(fd, 512).decode("ascii", "ignore").strip()
                    if raw:
                        dead_sids.append(bytes.fromhex(raw))
                except (OSError, ValueError):
                    pass
                try:
                    unlock_fd(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                pass
        return any_live, dead_sids

    def _protect_readonly_target(
        path: Path, sid_bytes: bytes, profile_name: str, *, is_dir: bool
    ) -> tuple[Path, bool, int, Path]:
        """Apply SE_DACL_PROTECTED + DENY(Write/Delete) + ALLOW(RX) using cross-process leases."""
        if is_reparse_point(path):
            raise UnsafePathError(f"Refusing readonly protection on reparse point: {path}")
        with _acl_lock(path):
            if is_reparse_point(path):
                raise UnsafePathError(f"Refusing readonly protection on reparse point: {path}")
            lease_dir = _target_lease_dir(path)
            lease_name = f"{profile_name.lower()}.lease"
            lease_path = lease_dir / lease_name
            any_live, dead_sids = _sweep_dead_target_leases(lease_dir, exclude_name=lease_name)

            handle = _open_acl_handle(path, is_dir=is_dir, write_dac=True)
            if handle is None:
                raise SandboxPolicyError(f"Cannot protect read-only root ACL on {path}")
            try:
                cur_protected, cur_aces = _read_dacl_aces(handle)
                user_sid = current_user_sid()
                owner_rights_sid = _sddl_to_sid_bytes("S-1-3-4")
                aap_sid = _sddl_to_sid_bytes(_ALL_APP_PACKAGES_SID)
                inherit_flags = (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE) if is_dir else 0
                state_path = lease_dir / "state.json"

                if not any_live or not state_path.is_file():
                    explicit_orig = [
                        [t, f, m, s.hex()]
                        for t, f, m, s in cur_aces
                        if not (f & _INHERITED_ACE) and s not in {sid_bytes, *dead_sids}
                    ]
                    state_bytes = json.dumps(
                        {"orig_protected": cur_protected, "orig_explicit": explicit_orig}
                    ).encode("utf-8")
                    s_fd = open_nofollow(state_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    try:
                        harden_owner_only(s_fd, is_dir=False)
                        os.write(s_fd, state_bytes)
                    finally:
                        os.close(s_fd)

                    new_aces: list[tuple[int, int, int, bytes]] = [
                        (
                            _ACCESS_DENIED_ACE_TYPE,
                            inherit_flags,
                            _FILE_DENY_WRITE_DELETE,
                            sid_bytes,
                        ),
                        (_ACCESS_ALLOWED_ACE_TYPE, inherit_flags, _FILE_RX, sid_bytes),
                        (_ACCESS_ALLOWED_ACE_TYPE, inherit_flags, 0x001F01FF, user_sid),
                    ]
                    skip_sids = {sid_bytes, owner_rights_sid, aap_sid, user_sid, *dead_sids}
                    for ace_type, ace_flags, mask, raw_sid in cur_aces:
                        if raw_sid in skip_sids:
                            continue
                        new_aces.append((ace_type, ace_flags & ~_INHERITED_ACE, mask, raw_sid))
                else:
                    skip_sids = {sid_bytes, *dead_sids}
                    new_aces = [
                        a for a in cur_aces if not (a[1] & _INHERITED_ACE) and a[3] not in skip_sids
                    ]
                    new_aces.append(
                        (_ACCESS_DENIED_ACE_TYPE, inherit_flags, _FILE_DENY_WRITE_DELETE, sid_bytes)
                    )
                    new_aces.append((_ACCESS_ALLOWED_ACE_TYPE, inherit_flags, _FILE_RX, sid_bytes))

                _write_dacl_aces(handle, True, new_aces, propagate_path=path if is_dir else None)
            finally:
                _kernel32.CloseHandle(handle)

            l_fd = open_nofollow(lease_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                harden_owner_only(l_fd, is_dir=False)
                os.write(l_fd, sid_bytes.hex().encode("ascii"))
                lock_fd(l_fd, exclusive=True, nonblocking=True)
            except BaseException:
                os.close(l_fd)
                lease_path.unlink(missing_ok=True)
                raise
            return (path, is_dir, l_fd, lease_path)

    def _release_readonly_target(
        path: Path, is_dir: bool, sid_bytes: bytes, lease_fd: int, lease_path: Path
    ) -> None:
        """Release one invocation's lease; restore orig_protected only when last lease exits."""
        try:
            unlock_fd(lease_fd)
        except OSError:
            pass
        try:
            os.close(lease_fd)
        except OSError:
            pass
        if not os.path.lexists(path) or is_reparse_point(path):
            try:
                lease_path.unlink(missing_ok=True)
            except OSError:
                pass
            return

        with _acl_lock(path):
            try:
                lease_path.unlink(missing_ok=True)
            except OSError:
                pass
            lease_dir = lease_path.parent
            any_live, dead_sids = _sweep_dead_target_leases(lease_dir)
            drop_sids = {sid_bytes, *dead_sids}

            handle = _open_acl_handle(path, is_dir=is_dir, write_dac=True)
            if handle is not None:
                try:
                    cur_protected, cur_aces = _read_dacl_aces(handle)
                    if any_live:
                        remaining = [
                            a
                            for a in cur_aces
                            if not (a[1] & _INHERITED_ACE) and a[3] not in drop_sids
                        ]
                        _write_dacl_aces(
                            handle,
                            cur_protected,
                            remaining,
                            propagate_path=path if is_dir else None,
                        )
                    else:
                        state_path = lease_dir / "state.json"
                        orig_protected = False
                        restored_aces: list[tuple[int, int, int, bytes]] | None = None
                        if state_path.is_file():
                            try:
                                doc = json.loads(state_path.read_text(encoding="utf-8"))
                                orig_protected = bool(doc.get("orig_protected", False))
                                restored_aces = [
                                    (int(t), int(f), int(m), bytes.fromhex(sh))
                                    for t, f, m, sh in doc.get("orig_explicit", [])
                                    if bytes.fromhex(sh) not in drop_sids
                                ]
                            except (OSError, ValueError, TypeError):
                                restored_aces = None
                        if restored_aces is None:
                            restored_aces = [
                                a
                                for a in cur_aces
                                if not (a[1] & _INHERITED_ACE) and a[3] not in drop_sids
                            ]
                        _write_dacl_aces(
                            handle,
                            orig_protected,
                            restored_aces,
                            propagate_path=path if is_dir else None,
                        )
                        try:
                            state_path.unlink(missing_ok=True)
                            lease_dir.rmdir()
                        except OSError:
                            pass
                except OSError:
                    pass
                finally:
                    _kernel32.CloseHandle(handle)

    def _remove_sid_aces(
        path: Path,
        sid_bytes: bytes,
        *,
        is_dir: bool,
        restore_unprotected_on_deny: bool = False,
        propagate: bool = False,
    ) -> None:
        _remove_sids_aces(
            path,
            {sid_bytes},
            is_dir=is_dir,
            restore_unprotected_on_deny=restore_unprotected_on_deny,
            propagate=propagate,
        )

    def _remove_sids_aces(
        path: Path,
        sid_set: set[bytes],
        *,
        is_dir: bool,
        restore_unprotected_on_deny: bool = False,
        propagate: bool = False,
    ) -> None:
        if not sid_set or not os.path.lexists(path) or is_reparse_point(path):
            return
        with _acl_lock(path):
            if not os.path.lexists(path) or is_reparse_point(path):
                return
            handle = _open_acl_handle(path, is_dir=is_dir, write_dac=True)
            if handle is None:
                return
            try:
                is_protected, aces = _read_dacl_aces(handle)
                had_sid_deny = any(
                    a[0] == _ACCESS_DENIED_ACE_TYPE and a[3] in sid_set for a in aces
                )
                filtered = [a for a in aces if (a[1] & _INHERITED_ACE) or a[3] not in sid_set]
                if len(filtered) != len(aces):
                    target_protected = (
                        False
                        if (restore_unprotected_on_deny and is_protected and had_sid_deny)
                        else is_protected
                    )
                    _write_dacl_aces(
                        handle,
                        target_protected,
                        filtered,
                        propagate_path=path if (propagate and is_dir) else None,
                    )
            except OSError:
                pass
            finally:
                _kernel32.CloseHandle(handle)

    def _grant_python_runtime(python_exe: str, sid_bytes: bytes, *, lpac: bool) -> list[Path]:
        """Grant RX on user-writable Python runtime dirs; return list of granted dirs."""
        seen: set[str] = set()
        granted_dirs: list[Path] = []
        candidates = [
            Path(python_exe).parent,
            Path(sys.base_prefix),
            Path(sys.prefix),
        ]
        for root in candidates:
            try:
                abs_root = Path(os.path.abspath(root))
                if is_reparse_point(abs_root):
                    abs_root = abs_root.resolve()
                key = str(abs_root).lower()
                if key in seen or not abs_root.is_dir() or is_reparse_point(abs_root):
                    continue
                seen.add(key)
                if _is_protected_os_dir(abs_root):
                    continue
                ok = _grant_sid_access(
                    abs_root,
                    sid_bytes,
                    _FILE_RX,
                    is_dir=True,
                    inherit=True,
                    skip_protected_os=True,
                    fail_if_unwritable=False,
                )
                if ok:
                    granted_dirs.append(abs_root)
                if lpac and not ok and abs_root == Path(os.path.abspath(sys.base_prefix)):
                    raise SandboxUnavailableError(
                        f"Python runtime directory {abs_root} is not LPAC-readable and lacks WRITE_DAC"
                    )
            except SandboxUnavailableError:
                raise
            except OSError:
                continue
        return granted_dirs


def verify_no_loopback_exemptions(sids: list[bytes]) -> None:
    """Verify non-admin firewallapi reports zero loopback exemptions for given SIDs."""
    if not IS_WINDOWS or not sids:
        return
    count = wintypes.DWORD(0)
    ptr = ctypes.c_void_p()
    rc = _firewallapi.NetworkIsolationGetAppContainerConfig(ctypes.byref(count), ctypes.byref(ptr))
    if rc != 0:
        raise SandboxPolicyError(f"NetworkIsolationGetAppContainerConfig failed (winerror={rc})")
    try:
        if count.value and ptr.value:
            arr = ctypes.cast(ptr, ctypes.POINTER(_SID_AND_ATTRIBUTES))
            for idx in range(count.value):
                sid_ptr = arr[idx].Sid
                if not sid_ptr:
                    continue
                for target in sids:
                    if _sid_equal_bytes(sid_ptr, target):
                        raise SandboxPolicyError(
                            "Kinaiya AppContainer SID has a Windows loopback exemption; refusing networked sandbox"
                        )
    finally:
        if ptr.value:
            _kernel32.HeapFree(_kernel32.GetProcessHeap(), 0, ptr)


def _is_ephemeral_name(name: str) -> bool:
    return bool(_EPHEMERAL_RW_CI_RE.fullmatch(name) or _EPHEMERAL_PROBE_CI_RE.fullmatch(name))


def _acquire_profile_lease(profile_name: str) -> tuple[int, Path]:
    pdir = _lease_root() / "profiles"
    ensure_owner_dir(pdir, inherit_children=False)
    lpath = pdir / f"{profile_name.lower()}.lock"
    lfd = open_nofollow(lpath, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        harden_owner_only(lfd, is_dir=False)
        lock_fd(lfd, exclusive=True, nonblocking=True)
        return lfd, lpath
    except BaseException:
        os.close(lfd)
        raise


def _release_profile_lease(lfd: int | None, lpath: Path | None) -> None:
    if lfd is not None:
        try:
            unlock_fd(lfd)
        except OSError:
            pass
        try:
            os.close(lfd)
        except OSError:
            pass
    if lpath is not None:
        try:
            lpath.unlink(missing_ok=True)
        except OSError:
            pass


def _is_profile_live_elsewhere(profile_name: str) -> bool:
    pdir = _lease_root() / "profiles"
    lpath = pdir / f"{profile_name.lower()}.lock"
    if not os.path.lexists(lpath):
        return False
    try:
        fd = open_nofollow(lpath, os.O_RDWR, 0o600)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            lock_fd(fd, exclusive=True, nonblocking=True)
        except (LockUnavailable, BlockingIOError):
            return True
        try:
            unlock_fd(fd)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def cleanup_orphaned_profiles(workspace: Path | str | None = None) -> int:
    """Sweep orphaned ephemeral Kinaiya profiles on startup without touching live ones."""
    if not IS_WINDOWS:
        return 0
    import winreg

    with _ACTIVE_EPHEMERAL_LOCK:
        active_lower = set(_ACTIVE_EPHEMERAL_PROFILES)

    orphans: dict[str, tuple[str, bytes]] = {}
    registered_sids: set[bytes] = set()

    # Primary source: Win32 AppContainer registry mappings created by userenv.CreateAppContainerProfile.
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _AC_MAPPINGS_SUBKEY) as root_key:
            subkey_count = winreg.QueryInfoKey(root_key)[0]
            for idx in range(subkey_count):
                try:
                    sid_str = winreg.EnumKey(root_key, idx)
                    try:
                        registered_sids.add(_sddl_to_sid_bytes(sid_str))
                    except OSError:
                        pass
                    with winreg.OpenKey(root_key, sid_str) as sub_key:
                        moniker = None
                        display_name = None
                        try:
                            moniker, _ = winreg.QueryValueEx(sub_key, "Moniker")
                        except FileNotFoundError:
                            pass
                        try:
                            display_name, _ = winreg.QueryValueEx(sub_key, "DisplayName")
                        except FileNotFoundError:
                            pass
                        candidate = moniker if isinstance(moniker, str) else display_name
                        if not isinstance(candidate, str) or not _is_ephemeral_name(candidate):
                            continue
                        if candidate.lower() in active_lower or _is_profile_live_elsewhere(
                            candidate
                        ):
                            continue
                        sid_bytes = _derive_profile_sid(candidate)
                        if sid_bytes is None:
                            try:
                                sid_bytes = _sddl_to_sid_bytes(sid_str)
                            except OSError:
                                continue
                        orphans[candidate.lower()] = (candidate, sid_bytes)
                except OSError:
                    continue
    except OSError:
        pass

    # Secondary source: firewallapi NetworkIsolationEnumAppContainers (deduplicated).
    count = wintypes.DWORD(0)
    ptr = ctypes.c_void_p()
    rc = _firewallapi.NetworkIsolationEnumAppContainers(0, ctypes.byref(count), ctypes.byref(ptr))
    if rc == 0:
        try:
            if count.value and ptr.value:
                arr = ctypes.cast(ptr, ctypes.POINTER(_INET_FIREWALL_APP_CONTAINER))
                for idx in range(count.value):
                    name = arr[idx].appContainerName
                    if not name or not _is_ephemeral_name(name):
                        continue
                    if (
                        name.lower() in active_lower
                        or name.lower() in orphans
                        or _is_profile_live_elsewhere(name)
                    ):
                        continue
                    if arr[idx].appContainerSid:
                        sid_len = _advapi32.GetLengthSid(arr[idx].appContainerSid)
                        sid_bytes = ctypes.string_at(arr[idx].appContainerSid, sid_len)
                        orphans[name.lower()] = (name, sid_bytes)
        finally:
            if ptr.value:
                _firewallapi.NetworkIsolationFreeAppContainers(ptr)

    orphan_sids = {sid_bytes for _, sid_bytes in orphans.values()}
    orphan_names = [name for name, _ in orphans.values()]

    if workspace is not None and orphan_sids:
        ws_path = Path(os.path.abspath(workspace))
        if ws_path.is_dir() and not is_reparse_point(ws_path):
            _remove_sids_aces(ws_path, orphan_sids, is_dir=True)
            remaining_entries = 4096

            def _sweep_ws(cur: Path, depth: int) -> None:
                nonlocal remaining_entries
                remaining_entries -= 1
                if remaining_entries < 0 or depth > 32 or is_reparse_point(cur):
                    return
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            ep = Path(entry.path)
                            if is_reparse_point(ep):
                                continue
                            is_d = entry.is_dir(follow_symlinks=False)
                            _remove_sids_aces(
                                ep,
                                orphan_sids,
                                is_dir=is_d,
                                restore_unprotected_on_deny=True,
                            )
                            if is_d:
                                _sweep_ws(ep, depth + 1)
                except OSError:
                    return

            _sweep_ws(ws_path, 0)

    # Also prune orphan & dead unregistered AppContainer SIDs from user-writable Python dirs
    py_exe = find_system_python()
    py_candidates = [Path(sys.base_prefix), Path(sys.prefix)]
    if py_exe:
        py_candidates.insert(0, Path(py_exe).parent)
    seen_py: set[str] = set()
    aap_sid = _sddl_to_sid_bytes(_ALL_APP_PACKAGES_SID)
    raap_sid = _sddl_to_sid_bytes(_ALL_RESTRICTED_APP_PACKAGES_SID)
    for raw_d in py_candidates:
        try:
            abs_d = Path(os.path.abspath(raw_d))
            if is_reparse_point(abs_d):
                abs_d = abs_d.resolve()
            key = str(abs_d).lower()
            if (
                key in seen_py
                or not abs_d.is_dir()
                or is_reparse_point(abs_d)
                or _is_protected_os_dir(abs_d)
            ):
                continue
            seen_py.add(key)
            prune_sids = set(orphan_sids)
            h_py = _open_acl_handle(abs_d, is_dir=True, write_dac=False)
            if h_py is not None:
                try:
                    _, py_aces = _read_dacl_aces(h_py)
                    for _, _, _, raw_sid in py_aces:
                        if raw_sid in (aap_sid, raap_sid) or raw_sid in registered_sids:
                            continue
                        try:
                            s_str = _sid_to_str(raw_sid)
                            if s_str.startswith("S-1-15-2-"):
                                prune_sids.add(raw_sid)
                        except OSError:
                            continue
                finally:
                    _kernel32.CloseHandle(h_py)
            if prune_sids:
                _remove_sids_aces(abs_d, prune_sids, is_dir=True, propagate=True)
        except OSError:
            continue

    removed = 0
    for name in orphan_names:
        if _userenv.DeleteAppContainerProfile(name) == 0:
            removed += 1
        lpath = _lease_root() / "profiles" / f"{name.lower()}.lock"
        try:
            lpath.unlink(missing_ok=True)
        except OSError:
            pass
    return removed


def _validate_readonly_tree(root: Path) -> None:
    """Validate readonly root tree: no reparse points, nNumberOfLinks == 1, bounded depth/entries."""
    remaining = 4096

    def walk(path: Path, depth: int) -> None:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 32:
            raise SandboxPolicyError("Read-only reference tree exceeds structural bound")
        if is_reparse_point(path):
            raise SandboxPolicyError(
                "Read-only reference cannot contain symlinks or reparse points"
            )
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode):
            fd = open_nofollow(path, os.O_RDONLY, share_for_replace=True)
            try:
                if os.fstat(fd).st_nlink != 1:
                    raise SandboxPolicyError("Read-only reference file has a hardlink alias")
            finally:
                os.close(fd)
            return
        if stat.S_ISDIR(st.st_mode):
            dir_fd = open_dir_nofollow(path)
            try:
                with scandir_dir(dir_fd) as entries:
                    for entry in entries:
                        walk(path / entry.name, depth + 1)
            finally:
                os.close(dir_fd)
            return
        raise SandboxPolicyError("Read-only reference entry is not a regular file or directory")

    walk(root, 0)


def _pin_non_delete_handles(paths: list[Path]) -> list[int]:
    """Open handles with FILE_SHARE_READ | FILE_SHARE_WRITE (omitting FILE_SHARE_DELETE)."""
    handles: list[int] = []
    try:
        for p in paths:
            if is_reparse_point(p):
                raise SandboxPolicyError(f"Cannot pin reparse point: {p}")
            is_dir = p.is_dir()
            flags = _FILE_FLAG_OPEN_REPARSE_POINT | (_FILE_FLAG_BACKUP_SEMANTICS if is_dir else 0)
            h = _kernel32.CreateFileW(
                str(p),
                _FILE_READ_ATTRIBUTES | _READ_CONTROL,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE,
                None,
                _OPEN_EXISTING,
                flags,
                None,
            )
            if h == _INVALID_HANDLE_VALUE or h is None:
                raise SandboxPolicyError(f"Cannot pin non-delete handle on {p}")
            handles.append(int(h))
        return handles
    except BaseException:
        for h in handles:
            _kernel32.CloseHandle(wintypes.HANDLE(h))
        raise


def pin_readonly_snapshot(
    src_fd: int,
    dst_path: Path,
    expected_sha256: str,
    maximum: int,
    *,
    executable: bool = False,
) -> tuple[int, Path]:
    """Copy a caller FD into owner-only dst_path, close write handle, reopen FILE_SHARE_READ only.

    Returns ``(win32_handle_int, dst_path)``. The caller MUST hold the handle open
    until the sandboxed child terminates, then CloseHandle and unlink dst_path.
    """
    if not IS_WINDOWS:
        raise RuntimeError("pin_readonly_snapshot is Windows-only")
    before = os.fstat(src_fd)
    if not stat.S_ISREG(before.st_mode) or not 1 <= before.st_size <= maximum:
        raise SandboxPolicyError("Native program snapshot size or type is invalid")
    ensure_owner_dir(dst_path.parent)
    wfd = open_nofollow(dst_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    closed = False
    orig_offset = os.lseek(src_fd, 0, os.SEEK_CUR)
    try:
        harden_owner_only(wfd, is_dir=False)
        hasher = hashlib.sha256()
        offset = 0
        os.lseek(src_fd, 0, os.SEEK_SET)
        while offset < before.st_size:
            chunk = os.read(src_fd, min(65536, before.st_size - offset))
            if not chunk:
                raise SandboxPolicyError("Native program snapshot changed during copy")
            hasher.update(chunk)
            written = 0
            while written < len(chunk):
                n = os.write(wfd, chunk[written:])
                if n <= 0:
                    raise SandboxPolicyError("Short write staging program snapshot")
                written += n
            offset += len(chunk)
        os.fsync(wfd)
        if hasher.hexdigest() != expected_sha256:
            raise SandboxPolicyError("Native program snapshot digest mismatch")
        os.close(wfd)
        closed = True

        # Reopen exclusively as GENERIC_READ + FILE_SHARE_READ ONLY (no write/delete share)
        handle = _kernel32.CreateFileW(
            str(dst_path),
            _GENERIC_READ,
            _FILE_SHARE_READ,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE or handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            # Verify digest on the pinned read-only handle via ReadFile
            verify_hasher = hashlib.sha256()
            buf = ctypes.create_string_buffer(65536)
            read_n = wintypes.DWORD(0)
            total = 0
            while (
                _kernel32.ReadFile(handle, buf, 65536, ctypes.byref(read_n), None)
                and read_n.value > 0
            ):
                verify_hasher.update(buf.raw[: read_n.value])
                total += read_n.value
                if total > maximum:
                    raise SandboxPolicyError("Pinned snapshot exceeded maximum bytes")
            if total != before.st_size or verify_hasher.hexdigest() != expected_sha256:
                raise SandboxPolicyError("Pinned snapshot changed after reopen")
            _ = executable
            return int(handle), dst_path
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise
    except BaseException:
        if not closed:
            try:
                os.close(wfd)
            except OSError:
                pass
        try:
            dst_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try:
            os.lseek(src_fd, orig_offset, os.SEEK_SET)
        except OSError:
            pass


def _build_env_block(env_map: dict[str, str]) -> bytes:
    """Build sorted UTF-16LE NUL-terminated Win32 environment block."""
    items: list[str] = []
    for k in sorted(env_map):
        v = env_map[k]
        if "\x00" in k or "\x00" in v or "=" in k:
            raise ValueError(f"Invalid environment variable entry: {k!r}")
        items.append(f"{k}={v}")
    joined = "\x00".join(items) + "\x00\x00"
    if not items:
        joined = "\x00\x00"
    return joined.encode("utf-16-le")


def _quote_cmdline(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv)


def _create_inheritable_pipe() -> tuple[int, int]:
    """Create anonymous pipe with both ends initially non-inheritable."""
    sa = _SECURITY_ATTRIBUTES()
    sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
    sa.lpSecurityDescriptor = None
    sa.bInheritHandle = False
    r_h = wintypes.HANDLE()
    w_h = wintypes.HANDLE()
    if not _kernel32.CreatePipe(ctypes.byref(r_h), ctypes.byref(w_h), ctypes.byref(sa), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(r_h.value), int(w_h.value)


def _open_nul_handle(*, write: bool) -> int:
    access = 0x40000000 if write else 0x80000000  # GENERIC_WRITE / GENERIC_READ
    h = _kernel32.CreateFileW("NUL", access, _FILE_SHARE_ALL, None, _OPEN_EXISTING, 0, None)
    if h == _INVALID_HANDLE_VALUE or h is None:
        raise ctypes.WinError(ctypes.get_last_error())
    return int(h)


def _create_job_object(
    *,
    memory_bytes: int | None = None,
    cpu_s: int | None = None,
    active_process_limit: int | None = None,
    ui_limit_all: bool = True,
) -> int:
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        if active_process_limit is not None:
            flags |= _JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            info.BasicLimitInformation.ActiveProcessLimit = active_process_limit
        if memory_bytes is not None:
            flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY | _JOB_OBJECT_LIMIT_JOB_MEMORY
            info.ProcessMemoryLimit = memory_bytes
            info.JobMemoryLimit = memory_bytes
        if cpu_s is not None:
            ticks = int(cpu_s) * 10_000_000
            flags |= _JOB_OBJECT_LIMIT_PROCESS_TIME | _JOB_OBJECT_LIMIT_JOB_TIME
            info.BasicLimitInformation.PerProcessUserTimeLimit = ticks
            info.BasicLimitInformation.PerJobUserTimeLimit = ticks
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


@dataclass
class Win32SandboxedProcess:
    """Handle to a spawned Win32 AppContainer/LPAC process bound to a Job Object."""

    pid: int
    process_handle: int
    job_handle: int
    stdin_handle: int | None
    stdout_handle: int | None
    stderr_handle: int | None
    profile_name: str
    ephemeral_profile: bool = False
    ephemeral_sid: bytes | None = None
    pinned_handles: list[int] = field(default_factory=list)
    deny_cleanup_paths: list[tuple[Any, ...]] = field(default_factory=list)
    ro_grant_cleanup_dirs: list[Path] = field(default_factory=list)
    extra_cleanup_files: list[Path] = field(default_factory=list)
    profile_lease_fd: int | None = None
    profile_lease_path: Path | None = None
    _returncode: int | None = None
    _cleaned: bool = False

    @property
    def returncode(self) -> int | None:
        return self.poll()

    def poll(self) -> int | None:
        if self._returncode is not None:
            return self._returncode
        if not self.process_handle:
            return self._returncode
        if _kernel32.WaitForSingleObject(wintypes.HANDLE(self.process_handle), 0) == _WAIT_OBJECT_0:
            code = wintypes.DWORD(0)
            if _kernel32.GetExitCodeProcess(
                wintypes.HANDLE(self.process_handle), ctypes.byref(code)
            ):
                self._returncode = int(code.value)
            else:
                self._returncode = 1
        return self._returncode

    def wait(self, timeout_s: float | None = None) -> int:
        if self._returncode is not None:
            return self._returncode
        ms = 0xFFFFFFFF if timeout_s is None else max(0, int(timeout_s * 1000))
        rc = _kernel32.WaitForSingleObject(wintypes.HANDLE(self.process_handle), ms)
        if rc == _WAIT_TIMEOUT:
            raise TimeoutError("Timed out waiting for sandboxed process")
        code = wintypes.DWORD(0)
        if _kernel32.GetExitCodeProcess(wintypes.HANDLE(self.process_handle), ctypes.byref(code)):
            self._returncode = int(code.value)
        else:
            self._returncode = 1
        return self._returncode

    def terminate_job(self, exit_code: int = 1) -> None:
        if self.job_handle:
            _kernel32.TerminateJobObject(wintypes.HANDLE(self.job_handle), exit_code)
        if self.process_handle and self.poll() is None:
            _kernel32.TerminateProcess(wintypes.HANDLE(self.process_handle), exit_code)

    def close_stdin(self) -> None:
        h = self.stdin_handle
        if h is not None:
            self.stdin_handle = None
            _kernel32.CloseHandle(wintypes.HANDLE(h))

    def read_stdout_chunk(self, size: int = 65536) -> bytes:
        h = self.stdout_handle
        if h is None:
            return b""
        buf = ctypes.create_string_buffer(size)
        nread = wintypes.DWORD(0)
        ok = _kernel32.ReadFile(wintypes.HANDLE(h), buf, size, ctypes.byref(nread), None)
        if not ok or nread.value == 0:
            return b""
        return buf.raw[: nread.value]

    def read_stderr_chunk(self, size: int = 32768) -> bytes:
        h = self.stderr_handle
        if h is None:
            return b""
        buf = ctypes.create_string_buffer(size)
        nread = wintypes.DWORD(0)
        ok = _kernel32.ReadFile(wintypes.HANDLE(h), buf, size, ctypes.byref(nread), None)
        if not ok or nread.value == 0:
            return b""
        return buf.raw[: nread.value]

    def write_stdin_bytes(self, data: bytes) -> None:
        h = self.stdin_handle
        if h is None:
            raise OSError("stdin pipe is closed")
        view = memoryview(data)
        offset = 0
        while offset < len(data):
            chunk = bytes(view[offset:])
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            written = wintypes.DWORD(0)
            ok = _kernel32.WriteFile(
                wintypes.HANDLE(h), buf, len(chunk), ctypes.byref(written), None
            )
            if not ok or written.value == 0:
                raise ctypes.WinError(ctypes.get_last_error())
            offset += written.value

    def close_pipes(self) -> None:
        for attr in ("stdin_handle", "stdout_handle", "stderr_handle"):
            h = getattr(self, attr)
            if h is not None:
                setattr(self, attr, None)
                _kernel32.CloseHandle(wintypes.HANDLE(h))

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        try:
            self.terminate_job(1)
            if self.process_handle:
                _kernel32.WaitForSingleObject(wintypes.HANDLE(self.process_handle), 2000)
                self.poll()
        finally:
            self.close_pipes()
            if self.job_handle:
                _kernel32.CloseHandle(wintypes.HANDLE(self.job_handle))
                self.job_handle = 0
            if self.process_handle:
                _kernel32.CloseHandle(wintypes.HANDLE(self.process_handle))
                self.process_handle = 0
            for h in self.pinned_handles:
                try:
                    _kernel32.CloseHandle(wintypes.HANDLE(h))
                except OSError:
                    pass
            self.pinned_handles.clear()
            for path in self.extra_cleanup_files:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            if self.ephemeral_profile and self.ephemeral_sid:
                for entry in self.deny_cleanup_paths:
                    if len(entry) == 4 and isinstance(entry[2], int) and isinstance(entry[3], Path):
                        target, is_dir, l_fd, l_path = entry
                        _release_readonly_target(target, is_dir, self.ephemeral_sid, l_fd, l_path)
                    else:
                        target, is_dir = entry
                        _remove_sid_aces(target, self.ephemeral_sid, is_dir=is_dir)
                for ro_dir in self.ro_grant_cleanup_dirs:
                    _remove_sid_aces(ro_dir, self.ephemeral_sid, is_dir=True, propagate=True)
                _release_profile_lease(self.profile_lease_fd, self.profile_lease_path)
                self.profile_lease_fd = None
                self.profile_lease_path = None
                _delete_profile_quiet(self.profile_name)
            else:
                for entry in self.deny_cleanup_paths:
                    if len(entry) == 4 and isinstance(entry[2], int) and isinstance(entry[3], Path):
                        _, _, l_fd, _ = entry
                        try:
                            unlock_fd(l_fd)
                        except OSError:
                            pass
                        try:
                            os.close(l_fd)
                        except OSError:
                            pass
                _release_profile_lease(self.profile_lease_fd, self.profile_lease_path)
                self.profile_lease_fd = None
                self.profile_lease_path = None
            with _ACTIVE_EPHEMERAL_LOCK:
                _ACTIVE_EPHEMERAL_PROFILES.discard(self.profile_name.lower())


def _spawn_appcontainer_process(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    profile_name: str,
    profile_sid: bytes,
    lpac: bool,
    capabilities: list[bytes],
    mitigations: int,
    restrict_child_process: bool,
    job_handle: int,
    capture_stdin: bool = False,
    capture_stdout: bool = True,
    capture_stderr: bool = True,
    merge_stderr_to_stdout: bool = False,
) -> Win32SandboxedProcess:
    """Core CreateProcessW AppContainer/LPAC launcher with explicit HANDLE_LIST."""
    if not argv:
        raise ValueError("argv must not be empty")
    exe_path = os.path.abspath(argv[0])
    cmdline = _quote_cmdline(argv)
    env_block = _build_env_block(env)
    ebuf = ctypes.create_string_buffer(env_block)

    sid_buf = ctypes.create_string_buffer(profile_sid, len(profile_sid))
    cap_bufs = [ctypes.create_string_buffer(c, len(c)) for c in capabilities]
    if cap_bufs:
        cap_arr = (_SID_AND_ATTRIBUTES * len(cap_bufs))()
        for idx, cb in enumerate(cap_bufs):
            cap_arr[idx].Sid = ctypes.cast(cb, ctypes.c_void_p)
            cap_arr[idx].Attributes = _SE_GROUP_ENABLED
        cap_ptr = ctypes.cast(cap_arr, ctypes.POINTER(_SID_AND_ATTRIBUTES))
    else:
        cap_arr = None
        cap_ptr = None

    sec_caps = _SECURITY_CAPABILITIES()
    sec_caps.AppContainerSid = ctypes.cast(sid_buf, ctypes.c_void_p)
    sec_caps.Capabilities = cap_ptr
    sec_caps.CapabilityCount = len(cap_bufs)
    sec_caps.Reserved = 0

    stdin_parent: int | None = None
    stdout_parent: int | None = None
    stderr_parent: int | None = None
    child_handles: list[int] = []
    unique_child_handles: list[int] = []
    attr_buf = None
    attr_list_initialized = False
    proc_info = _PROCESS_INFORMATION()
    created_ok = False
    try:
        if capture_stdin:
            child_in, stdin_parent = _create_inheritable_pipe()
        else:
            child_in = _open_nul_handle(write=False)
        child_handles.append(child_in)

        if capture_stdout:
            stdout_parent, child_out = _create_inheritable_pipe()
        else:
            child_out = _open_nul_handle(write=True)
        child_handles.append(child_out)

        if merge_stderr_to_stdout:
            child_err = child_out
        elif capture_stderr:
            stderr_parent, child_err = _create_inheritable_pipe()
            child_handles.append(child_err)
        else:
            child_err = _open_nul_handle(write=True)
            child_handles.append(child_err)

        for ch in child_handles:
            if not _kernel32.SetHandleInformation(
                wintypes.HANDLE(ch), _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT
            ):
                raise ctypes.WinError(ctypes.get_last_error())

        unique_child_handles = list(dict.fromkeys(child_handles))
        handle_arr = (wintypes.HANDLE * len(unique_child_handles))(
            *(wintypes.HANDLE(h) for h in unique_child_handles)
        )

        mitigation_val = ctypes.c_uint64(mitigations)
        child_policy_val = wintypes.DWORD(_PROCESS_CREATION_CHILD_PROCESS_RESTRICTED)
        lpac_val = wintypes.DWORD(_PROCESS_CREATION_ALL_APPLICATION_PACKAGES_OPT_OUT)

        attr_count = 3  # SECURITY_CAPABILITIES + MITIGATION_POLICY + HANDLE_LIST
        if lpac:
            attr_count += 1
        if restrict_child_process:
            attr_count += 1

        attr_size = ctypes.c_size_t(0)
        _kernel32.InitializeProcThreadAttributeList(None, attr_count, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not _kernel32.InitializeProcThreadAttributeList(
            attr_buf, attr_count, 0, ctypes.byref(attr_size)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        attr_list_initialized = True
        updates: list[tuple[int, ctypes.c_void_p, int]] = [
            (
                _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                ctypes.cast(ctypes.byref(sec_caps), ctypes.c_void_p),
                ctypes.sizeof(sec_caps),
            ),
            (
                _PROC_THREAD_ATTRIBUTE_MITIGATION_POLICY,
                ctypes.cast(ctypes.byref(mitigation_val), ctypes.c_void_p),
                ctypes.sizeof(mitigation_val),
            ),
            (
                _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                ctypes.cast(handle_arr, ctypes.c_void_p),
                ctypes.sizeof(handle_arr),
            ),
        ]
        if lpac:
            updates.append(
                (
                    _PROC_THREAD_ATTRIBUTE_ALL_APPLICATION_PACKAGES_POLICY,
                    ctypes.cast(ctypes.byref(lpac_val), ctypes.c_void_p),
                    ctypes.sizeof(lpac_val),
                )
            )
        if restrict_child_process:
            updates.append(
                (
                    _PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY,
                    ctypes.cast(ctypes.byref(child_policy_val), ctypes.c_void_p),
                    ctypes.sizeof(child_policy_val),
                )
            )
        for attr_id, ptr, sz in updates:
            if not _kernel32.UpdateProcThreadAttribute(attr_buf, 0, attr_id, ptr, sz, None, None):
                raise ctypes.WinError(ctypes.get_last_error())

        siex = _STARTUPINFOEXW()
        siex.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        siex.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        siex.StartupInfo.hStdInput = wintypes.HANDLE(child_in)
        siex.StartupInfo.hStdOutput = wintypes.HANDLE(child_out)
        siex.StartupInfo.hStdError = wintypes.HANDLE(child_err)
        siex.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        creation_flags = (
            _EXTENDED_STARTUPINFO_PRESENT
            | _CREATE_SUSPENDED
            | _CREATE_NEW_PROCESS_GROUP
            | _CREATE_UNICODE_ENVIRONMENT
            | _CREATE_NO_WINDOW
        )
        ok = _kernel32.CreateProcessW(
            exe_path,
            ctypes.create_unicode_buffer(cmdline),
            None,
            None,
            True,
            creation_flags,
            ctypes.cast(ebuf, ctypes.c_void_p),
            str(cwd),
            ctypes.byref(siex),
            ctypes.byref(proc_info),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise SandboxUnavailableError(
                f"CreateProcessW failed under AppContainer/LPAC ({profile_name}): winerror={err}"
            )
        created_ok = True
        if not _kernel32.AssignProcessToJobObject(wintypes.HANDLE(job_handle), proc_info.hProcess):
            err = ctypes.get_last_error()
            _kernel32.TerminateProcess(proc_info.hProcess, 1)
            raise SandboxUnavailableError(f"AssignProcessToJobObject failed: winerror={err}")
        if _kernel32.ResumeThread(proc_info.hThread) == 0xFFFFFFFF:
            err = ctypes.get_last_error()
            _kernel32.TerminateJobObject(wintypes.HANDLE(job_handle), 1)
            raise SandboxUnavailableError(f"ResumeThread failed: winerror={err}")
        _kernel32.CloseHandle(proc_info.hThread)
        proc_info.hThread = None
        return Win32SandboxedProcess(
            pid=int(proc_info.dwProcessId),
            process_handle=int(proc_info.hProcess),
            job_handle=job_handle,
            stdin_handle=stdin_parent,
            stdout_handle=stdout_parent,
            stderr_handle=stderr_parent,
            profile_name=profile_name,
        )
    except BaseException:
        if created_ok:
            if proc_info.hThread:
                _kernel32.CloseHandle(proc_info.hThread)
            if proc_info.hProcess:
                _kernel32.TerminateProcess(proc_info.hProcess, 1)
                _kernel32.CloseHandle(proc_info.hProcess)
        for ph in (stdin_parent, stdout_parent, stderr_parent):
            if ph is not None:
                _kernel32.CloseHandle(wintypes.HANDLE(ph))
        raise
    finally:
        if attr_list_initialized and attr_buf is not None:
            _kernel32.DeleteProcThreadAttributeList(attr_buf)
        for ch in unique_child_handles or list(dict.fromkeys(child_handles)):
            _kernel32.CloseHandle(wintypes.HANDLE(ch))


def read_pipes_bounded(
    proc: Win32SandboxedProcess,
    *,
    limit_bytes: int,
    timeout_s: float,
    cancel_event: threading.Event | None = None,
) -> tuple[bytes, bytes]:
    """Bounded non-blocking pipe reader using reader threads + Queue + <=100ms cancel polling."""
    if cancel_event is not None and cancel_event.is_set():
        proc.terminate_job(1)
        raise SandboxCancelledError("candidate cancelled before start")

    q: queue.Queue[tuple[str, bytes | None]] = queue.Queue()

    def reader(tag: str, handle: int | None) -> None:
        if handle is None:
            q.put((tag, None))
            return
        buf = ctypes.create_string_buffer(65536)
        nread = wintypes.DWORD(0)
        try:
            while True:
                ok = _kernel32.ReadFile(
                    wintypes.HANDLE(handle), buf, 65536, ctypes.byref(nread), None
                )
                if not ok or nread.value == 0:
                    break
                q.put((tag, buf.raw[: nread.value]))
        finally:
            q.put((tag, None))

    threads: list[threading.Thread] = []
    for tag, h in (("out", proc.stdout_handle), ("err", proc.stderr_handle)):
        t = threading.Thread(target=reader, args=(tag, h), daemon=True)
        t.start()
        threads.append(t)

    out = bytearray()
    err = bytearray()
    open_streams = 2
    deadline = time.monotonic() + float(timeout_s)
    try:
        while open_streams > 0:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate_job(1)
                raise SandboxCancelledError("candidate cancelled; Job Object killed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.terminate_job(1)
                raise SandboxTimeoutError(f"candidate wall timeout after {timeout_s}s")
            try:
                tag, chunk = q.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if chunk is None:
                open_streams -= 1
                continue
            target = out if tag == "out" else err
            target.extend(chunk)
            if len(target) > limit_bytes:
                proc.terminate_job(1)
                raise SandboxOutputExceededError(
                    f"candidate output exceeded {limit_bytes} bytes; Job Object killed"
                )

        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate_job(1)
                raise SandboxCancelledError("candidate cancelled; Job Object killed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.terminate_job(1)
                raise SandboxTimeoutError(f"candidate wall timeout after {timeout_s}s")
            try:
                proc.wait(timeout_s=min(remaining, 0.1))
            except TimeoutError:
                continue
    finally:
        if proc.poll() is None:
            proc.terminate_job(1)
        proc.close_pipes()
        for t in threads:
            t.join(timeout=1.0)
        try:
            proc.wait(timeout_s=2.0)
        except TimeoutError:
            proc.terminate_job(1)
    return bytes(out), bytes(err)


def is_available() -> tuple[bool, str | None]:
    """Return (True, None) if Win32 LPAC/AppContainer sandbox + Python are usable."""
    if not IS_WINDOWS:
        return False, "win32_sandbox requires Windows"
    py = find_system_python()
    if py is None:
        return False, "no usable non-WindowsApps Python runtime found"
    try:
        _ensure_profile(f"{_PURE_PREFIX}avail", "Kinaiya availability check")
    except Exception as exc:
        return False, str(exc)
    return True, None


def run_pure_sandbox(
    argv: list[str],
    *,
    work_dir: Path,
    ro_dirs: tuple[Path, ...] = (),
    rw_dirs: tuple[Path, ...] = (),
    ro_files: tuple[Path, ...] = (),
    memory_mb: int = 256,
    cpu_s: int = 15,
    wall_timeout_s: float = 10.0,
    output_bytes: int = 65_536,
    cancel_event: threading.Event | None = None,
    layout_root: Path | str | None = None,
    profile_suffix: str | None = None,
    allow_child_processes: bool = False,
) -> tuple[int, bytes, bytes]:
    """Run a command inside Kinaiya.PureSandbox.<id> LPAC with bounded pipes & Job limits."""
    if not IS_WINDOWS:
        raise SandboxUnavailableError("run_pure_sandbox is Windows-only")
    lid = profile_suffix or layout_id_for(layout_root)
    profile_name = f"{_PURE_PREFIX}{lid}"
    sid_bytes = _ensure_profile(profile_name, "Kinaiya PureSandbox LPAC")

    python_exe = argv[0] if argv else find_system_python()
    if python_exe:
        _grant_python_runtime(python_exe, sid_bytes, lpac=False)

    for d in ro_dirs:
        _grant_sid_access(
            Path(d), sid_bytes, _FILE_RX, is_dir=True, inherit=True, fail_if_unwritable=True
        )
    for f in ro_files:
        _grant_sid_access(
            Path(f), sid_bytes, _FILE_RX, is_dir=False, inherit=False, fail_if_unwritable=True
        )
    for d in (work_dir, *rw_dirs):
        _grant_sid_access(
            Path(d),
            sid_bytes,
            _FILE_RWX_DELETE_NO_DC,
            is_dir=True,
            inherit=True,
            fail_if_unwritable=True,
        )

    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    env = {
        "PATH": f"{sys_root}\\System32;{sys_root}",
        "SystemRoot": sys_root,
        "LOCALAPPDATA": str(work_dir),
        "TEMP": str(work_dir),
        "TMP": str(work_dir),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    job = _create_job_object(
        memory_bytes=int(memory_mb) * 1024 * 1024,
        cpu_s=int(cpu_s),
        active_process_limit=None if allow_child_processes else 1,
        ui_limit_all=True,
    )
    # Note on Windows 11 24H2 CPython compatibility:
    # - python3XX.dll embeds an RT_MANIFEST whose SxS activation context creation
    #   (csrss.exe BaseSrvSxsCreateActivationContext) fails with 0xC0000022 if
    #   ALL_APPLICATION_PACKAGES_POLICY_BLOCK (LPAC) is set; Standard AppContainer
    #   with zero capabilities + SE_DACL_PROTECTED owner-only ACLs (zero S-1-15-2-1)
    #   denies all private/home files and all network access.
    # - Combining PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY with
    #   SECURITY_CAPABILITIES fails process init (0xC0000142), so child process
    #   creation is blocked in-kernel by JOB_OBJECT_LIMIT_ACTIVE_PROCESS=1.
    proc = None
    try:
        proc = _spawn_appcontainer_process(
            argv,
            cwd=work_dir,
            env=env,
            profile_name=profile_name,
            profile_sid=sid_bytes,
            lpac=False,
            capabilities=[],
            mitigations=_PURE_MITIGATIONS,
            restrict_child_process=False,
            job_handle=job,
            capture_stdin=False,
            capture_stdout=True,
            capture_stderr=True,
        )
        out, err = read_pipes_bounded(
            proc,
            limit_bytes=output_bytes,
            timeout_s=wall_timeout_s,
            cancel_event=cancel_event,
        )
        code = proc.poll()
        return (1 if code is None else code), out, err
    finally:
        if proc is not None:
            proc.cleanup()
        else:
            _kernel32.CloseHandle(wintypes.HANDLE(job))


def spawn_workspace_sandbox(
    argv: list[str],
    *,
    workspace: Path,
    cwd: Path,
    deny_write: bool,
    network: bool,
    readonly_roots: tuple[Path, ...] = (),
    protected_roots: tuple[Path, ...] = (),
    extra_ro_dirs: tuple[Path, ...] = (),
    extra_ro_files: tuple[Path, ...] = (),
    extra_rw_dirs: tuple[Path, ...] = (),
    extra_env: dict[str, str] | None = None,
    memory_bytes: int | None = None,
    cpu_s: int | None = None,
    capture_stdin: bool = False,
    capture_stdout: bool = True,
    capture_stderr: bool = True,
    merge_stderr_to_stdout: bool = False,
    layout_root: Path | str | None = None,
) -> Win32SandboxedProcess:
    """Spawn a process inside WorkspaceRO / WorkspaceRW (or ephemeral RW) AppContainer."""
    if not IS_WINDOWS:
        raise SandboxUnavailableError("spawn_workspace_sandbox is Windows-only")
    ws = Path(os.path.abspath(workspace))
    if not ws.is_dir() or is_reparse_point(ws):
        raise SandboxPolicyError("Workspace directory is missing or a reparse point")

    nested_ro = tuple(
        sorted(
            {
                ws if r in ws.parents else Path(os.path.abspath(r))
                for r in readonly_roots
                if Path(os.path.abspath(r)) == ws
                or ws in Path(os.path.abspath(r)).parents
                or Path(os.path.abspath(r)) in ws.parents
            },
            key=lambda p: (len(p.parts), str(p)),
        )
    )
    nested_protected: list[Path] = []
    for raw_p in protected_roots:
        p = Path(os.path.abspath(raw_p))
        try:
            p.relative_to(ws)
        except ValueError:
            continue
        if not p.exists() or is_reparse_point(p):
            raise SandboxPolicyError(
                f"Protected root {p} is nested in workspace but missing or unsafe on host"
            )
        nested_protected.append(p)

    workspace_is_ro = deny_write or any(r == ws for r in nested_ro)
    specific_ro = [r for r in nested_ro if r != ws]
    needs_ephemeral = (not workspace_is_ro) and bool(specific_ro or nested_protected)

    lid = layout_id_for(layout_root or ws)
    if workspace_is_ro:
        profile_name = f"{_RO_PREFIX}{lid}"
    elif needs_ephemeral:
        profile_name = f"{_RW_PREFIX}{lid}.{uuid.uuid4().hex[:12]}"
    else:
        profile_name = f"{_RW_PREFIX}{lid}"

    sid_bytes = _ensure_profile(profile_name, f"Kinaiya {profile_name}")
    profile_lease_fd: int | None = None
    profile_lease_path: Path | None = None
    if needs_ephemeral:
        with _ACTIVE_EPHEMERAL_LOCK:
            _ACTIVE_EPHEMERAL_PROFILES.add(profile_name.lower())
        profile_lease_fd, profile_lease_path = _acquire_profile_lease(profile_name)
    pinned_handles: list[int] = []
    deny_cleanup_paths: list[tuple[Any, ...]] = []
    ro_grant_cleanup_dirs: list[Path] = []

    try:
        # Validate and pin readonly_roots before granting AppContainer ACLs
        for root in specific_ro:
            _validate_readonly_tree(root)

        if network:
            internet_sid = _sddl_to_sid_bytes(_INTERNET_CLIENT_SID)
            verify_no_loopback_exemptions([sid_bytes, internet_sid])
            capabilities = [internet_sid]
        else:
            capabilities = []

        # Grant Python/exe runtime dirs if user-writable (never OS dirs)
        if argv:
            exe_dir = Path(os.path.abspath(argv[0])).parent
            if not _is_protected_os_dir(exe_dir) and not is_reparse_point(exe_dir):
                if (
                    _grant_sid_access(
                        exe_dir,
                        sid_bytes,
                        _FILE_RX,
                        is_dir=True,
                        inherit=True,
                        fail_if_unwritable=False,
                    )
                    and needs_ephemeral
                ):
                    ro_grant_cleanup_dirs.append(exe_dir)
        for d in extra_ro_dirs:
            dp = Path(os.path.abspath(d))
            if not _is_protected_os_dir(dp) and not is_reparse_point(dp):
                if (
                    _grant_sid_access(
                        dp, sid_bytes, _FILE_RX, is_dir=True, inherit=True, fail_if_unwritable=False
                    )
                    and needs_ephemeral
                    and dp not in ro_grant_cleanup_dirs
                ):
                    ro_grant_cleanup_dirs.append(dp)
        for f in extra_ro_files:
            _grant_sid_access(
                Path(f), sid_bytes, _FILE_RX, is_dir=False, inherit=False, fail_if_unwritable=False
            )
        for d in extra_rw_dirs:
            _grant_sid_access(
                Path(d),
                sid_bytes,
                _FILE_RWX_DELETE_NO_DC,
                is_dir=True,
                inherit=True,
                fail_if_unwritable=True,
            )

        if workspace_is_ro:
            _grant_sid_access(
                ws, sid_bytes, _FILE_RX, is_dir=True, inherit=True, fail_if_unwritable=True
            )
        else:
            # Workspace grant WITHOUT FILE_DELETE_CHILD (0x0040)
            _grant_sid_access(
                ws,
                sid_bytes,
                _FILE_RWX_DELETE_NO_DC,
                is_dir=True,
                inherit=True,
                fail_if_unwritable=True,
            )
            if needs_ephemeral:
                # Pin non-delete-shared handles on readonly_roots, their ancestors, and protected roots
                to_pin: list[Path] = []
                for root in specific_ro:
                    cur = ws
                    for part in root.relative_to(ws).parts:
                        cur = cur / part
                        if cur not in to_pin:
                            to_pin.append(cur)
                for p_root in nested_protected:
                    if p_root not in to_pin:
                        to_pin.append(p_root)
                pinned_handles = _pin_non_delete_handles(to_pin)
                for target in (*specific_ro, *nested_protected):
                    is_dir = target.is_dir()
                    deny_cleanup_paths.append(
                        _protect_readonly_target(target, sid_bytes, profile_name, is_dir=is_dir)
                    )
                deny_cleanup_paths.append((ws, True))

        sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
        pwsh_dir = ""
        if argv:
            pwsh_dir = str(Path(os.path.abspath(argv[0])).parent)
        path_parts = [
            f"{sys_root}\\System32",
            sys_root,
            f"{sys_root}\\System32\\WindowsPowerShell\\v1.0",
        ]
        if pwsh_dir and pwsh_dir not in path_parts:
            path_parts.insert(0, pwsh_dir)
        tmp_dir = str(extra_rw_dirs[0]) if extra_rw_dirs else str(ws)
        env = {
            "PATH": ";".join(path_parts),
            "SystemRoot": sys_root,
            "WINDIR": sys_root,
            "LOCALAPPDATA": tmp_dir,
            "TEMP": tmp_dir,
            "TMP": tmp_dir,
            "PATHEXT": ".COM;.EXE;.BAT;.CMD;.PS1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if extra_env:
            env.update(extra_env)

        job = _create_job_object(
            memory_bytes=memory_bytes,
            cpu_s=cpu_s,
            active_process_limit=None,
            ui_limit_all=True,
        )
        try:
            proc = _spawn_appcontainer_process(
                argv,
                cwd=cwd,
                env=env,
                profile_name=profile_name,
                profile_sid=sid_bytes,
                lpac=False,
                capabilities=capabilities,
                mitigations=_SHELL_MITIGATIONS,
                restrict_child_process=False,
                job_handle=job,
                capture_stdin=capture_stdin,
                capture_stdout=capture_stdout,
                capture_stderr=capture_stderr,
                merge_stderr_to_stdout=merge_stderr_to_stdout,
            )
            proc.ephemeral_profile = needs_ephemeral
            proc.ephemeral_sid = sid_bytes if needs_ephemeral else None
            proc.pinned_handles = pinned_handles
            proc.deny_cleanup_paths = deny_cleanup_paths
            proc.ro_grant_cleanup_dirs = ro_grant_cleanup_dirs
            proc.profile_lease_fd = profile_lease_fd
            proc.profile_lease_path = profile_lease_path
            return proc
        except BaseException:
            _kernel32.CloseHandle(wintypes.HANDLE(job))
            raise
    except BaseException:
        for h in pinned_handles:
            _kernel32.CloseHandle(wintypes.HANDLE(h))
        if needs_ephemeral:
            for entry in deny_cleanup_paths:
                if len(entry) == 4 and isinstance(entry[2], int) and isinstance(entry[3], Path):
                    target, is_dir, l_fd, l_path = entry
                    _release_readonly_target(target, is_dir, sid_bytes, l_fd, l_path)
                else:
                    target, is_dir = entry
                    _remove_sid_aces(target, sid_bytes, is_dir=is_dir)
            for ro_dir in ro_grant_cleanup_dirs:
                _remove_sid_aces(ro_dir, sid_bytes, is_dir=True, propagate=True)
            _release_profile_lease(profile_lease_fd, profile_lease_path)
            _delete_profile_quiet(profile_name)
            with _ACTIVE_EPHEMERAL_LOCK:
                _ACTIVE_EPHEMERAL_PROFILES.discard(profile_name.lower())
        raise


def spawn_mcp_stdio(
    command: str,
    args: list[str],
    *,
    workspace: Path,
    deny_write: bool,
    network: bool,
    readonly_roots: tuple[Path, ...] = (),
    protected_roots: tuple[Path, ...] = (),
    secret_env: dict[str, str] | None = None,
    memory_bytes: int = 512 * 1024 * 1024,
    cpu_s: int = 120,
    layout_root: Path | str | None = None,
) -> Win32SandboxedProcess:
    """Spawn a local stdio MCP server in AppContainer with lpEnvironment secrets (zero argv leaks)."""
    if not IS_WINDOWS:
        raise SandboxUnavailableError("spawn_mcp_stdio is Windows-only")
    exe = shutil.which(command) or command
    exe_path = Path(os.path.abspath(exe))
    if not exe_path.is_file() or _is_windowsapps_stub(exe_path):
        raise SandboxUnavailableError(f"MCP stdio command unavailable or unsafe: {command!r}")
    return spawn_workspace_sandbox(
        [str(exe_path), *args],
        workspace=workspace,
        cwd=workspace,
        deny_write=deny_write,
        network=network,
        readonly_roots=readonly_roots,
        protected_roots=protected_roots,
        extra_env=dict(secret_env or {}),
        memory_bytes=memory_bytes,
        cpu_s=cpu_s,
        capture_stdin=True,
        capture_stdout=True,
        capture_stderr=True,
        merge_stderr_to_stdout=False,
        layout_root=layout_root,
    )


def spawn_pi_sandbox(
    argv: list[str],
    *,
    workspace: Path,
    sdk_dir: Path,
    agent_dir: Path,
    history_dir: Path,
    peer_script: Path,
    allow_network: bool,
    protected_roots: tuple[Path, ...] = (),
) -> Win32SandboxedProcess:
    """Spawn Pi SDK peer in AppContainer with explicit RO/RW grants and no parent env leaks."""
    if not IS_WINDOWS:
        raise SandboxUnavailableError("spawn_pi_sandbox is Windows-only")
    return spawn_workspace_sandbox(
        argv,
        workspace=workspace,
        cwd=workspace,
        deny_write=False,
        network=allow_network,
        readonly_roots=(),
        protected_roots=protected_roots,
        extra_ro_dirs=(sdk_dir,),
        extra_ro_files=(peer_script,),
        extra_rw_dirs=(agent_dir, history_dir),
        capture_stdin=True,
        capture_stdout=True,
        capture_stderr=False,
        merge_stderr_to_stdout=False,
        layout_root=workspace,
    )


def run_preflight_probe() -> dict[str, Any]:
    """Run live positive + negative LPAC preflight probe (no Admin/Hyper-V required)."""
    if not IS_WINDOWS:
        return {"ok": False, "error": "win32_sandbox preflight probe is Windows-only"}
    python_exe = find_system_python()
    if not python_exe:
        return {"ok": False, "error": "No valid non-WindowsApps Python executable found"}

    with (
        tempfile.TemporaryDirectory(prefix="kinaiya-probe-priv-") as priv_dir,
        tempfile.TemporaryDirectory(prefix="kinaiya-probe-work-") as work_dir,
    ):
        priv = Path(priv_dir)
        work = Path(work_dir)
        harden_owner_only(priv, is_dir=True)
        canary = priv / "canary.txt"
        canary.write_text("TOP_SECRET_CANARY", encoding="utf-8")
        harden_owner_only(canary, is_dir=False)

        # 1. Positive probe: allow python.exe -c "print('ok')" in PureSandbox LPAC
        code_ok, out_ok, err_ok = run_pure_sandbox(
            [python_exe, "-c", "print('ok')"],
            work_dir=work,
            profile_suffix="probe",
        )
        if code_ok != 0 or out_ok.decode("utf-8", "replace").strip() != "ok":
            return {
                "ok": False,
                "stage": "positive_noop",
                "exit_code": code_ok,
                "stdout": out_ok.decode("utf-8", "replace"),
                "stderr": err_ok.decode("utf-8", "replace"),
            }

        # 2. Negative file probe: deny reading owner-only canary
        canary_code = (
            "import sys\n"
            f"try:\n    open({str(canary)!r}, 'r').read()\n"
            "except PermissionError:\n    print('DENIED')\n    sys.exit(0)\n"
            "print('ALLOWED')\nsys.exit(1)\n"
        )
        code_c, out_c, err_c = run_pure_sandbox(
            [python_exe, "-c", canary_code],
            work_dir=work,
            profile_suffix="probe",
        )
        if code_c != 0 or out_c.decode("utf-8", "replace").strip() != "DENIED":
            return {
                "ok": False,
                "stage": "negative_canary_read",
                "exit_code": code_c,
                "stdout": out_c.decode("utf-8", "replace"),
                "stderr": err_c.decode("utf-8", "replace"),
            }

        # 3. Negative socket probe: deny creating/connecting socket
        sock_code = (
            "import socket, sys\n"
            "for target in (('1.1.1.1', 80), ('127.0.0.1', 8760)):\n"
            "    try:\n"
            "        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "        s.settimeout(0.3)\n"
            "        s.connect(target)\n"
            "        print('SOCKET_ALLOWED', target)\n"
            "        sys.exit(1)\n"
            "    except OSError:\n"
            "        pass\n"
            "print('SOCKET_DENIED')\n"
            "sys.exit(0)\n"
        )
        code_s, out_s, err_s = run_pure_sandbox(
            [python_exe, "-c", sock_code],
            work_dir=work,
            profile_suffix="probe",
        )
        if code_s != 0 or out_s.decode("utf-8", "replace").strip() != "SOCKET_DENIED":
            return {
                "ok": False,
                "stage": "negative_socket",
                "exit_code": code_s,
                "stdout": out_s.decode("utf-8", "replace"),
                "stderr": err_s.decode("utf-8", "replace"),
            }

    return {
        "ok": True,
        "profile": f"{_PURE_PREFIX}probe",
        "python": python_exe,
        "positive_noop": "ok",
        "negative_canary_read": "denied",
        "negative_socket": "denied",
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kinaiya Win32 sandbox diagnostics")
    parser.add_argument(
        "--preflight-probe",
        action="store_true",
        help="Run live positive+negative LPAC sandbox preflight probe",
    )
    args = parser.parse_args(argv)
    if args.preflight_probe:
        result = run_preflight_probe()
        print(json.dumps(result, indent=2))
        return 0 if result.get("ok") else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())

"""Small bounded Whistle protocol; no HTTP, credentials, audio files or downloads."""

import asyncio
import ctypes
import json
import os
import re
import socket
import stat
import struct
import sys
import threading
import time
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

MAX_CONTROL_BYTES = 4096
MAX_RESPONSE_BYTES = 128 * 1024
VERSION = 1


class JsonProtocolError(ValueError):
    """Existing bounded JSON rejection with a constant, payload-free reason."""

    _MESSAGES = {
        "size_limit": "Whistle IPC message exceeds its bound",
        "duplicate_key": "Duplicate IPC field",
        "non_finite": "Non-finite IPC number",
        "nesting_limit": "Whistle IPC nesting exceeds its bound",
        "not_object": "Whistle IPC requires an object",
    }

    def __init__(self, reason):
        if type(reason) is not str or reason not in self._MESSAGES:
            raise ValueError("Unknown JSON protocol rejection reason")
        self.reason = reason
        super().__init__(self._MESSAGES[reason])


def socket_path(directory, pid):
    path = Path(directory) / f"{pid}.sock"
    if not IS_WINDOWS and len(os.fsencode(path)) > 100:
        raise ValueError("Whistle requires a short private Unix socket path")
    return path


def private_directory(directory, *, allowed_sids=()):
    path = Path(directory)
    if IS_WINDOWS:
        from core.platform.fs import has_reparse_point_ancestor, is_reparse_point

        if not path.is_absolute() or is_reparse_point(path) or has_reparse_point_ancestor(path):
            raise ValueError("Whistle IPC directory must be owner-private")
        allowed = tuple(s for s in allowed_sids if s)
        if not allowed:
            ac = current_appcontainer_sid()
            if ac is not None:
                allowed = (ac,)
        verify_sandbox_acl(path, is_dir=True, allowed_sids=allowed, label="Whistle IPC directory")
        return path
    info = path.lstat()
    if (
        not path.is_absolute()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("Whistle IPC directory must be owner-private")
    return path


def verify_sandbox_acl(
    path_or_fd, *, is_dir: bool = False, allowed_sids=(), label: str = "file"
) -> None:
    """Verify owner-only ACL plus an optional explicit list of AppContainer SIDs."""
    from core.platform.security import verify_owner_only

    if not IS_WINDOWS:
        verify_owner_only(path_or_fd, is_dir=is_dir, label=label)
        return
    allowed = tuple(s for s in allowed_sids if s)
    if not allowed:
        ac = current_appcontainer_sid()
        if ac is not None:
            allowed = (ac,)
    if not allowed:
        verify_owner_only(path_or_fd, is_dir=is_dir, label=label)
        return

    import msvcrt

    from core.platform.fs import has_reparse_point_ancestor
    from core.platform.security import (
        _ACCESS_ALLOWED_ACE_TYPE,
        _ACE_HEADER,
        _ACL_SIZE_INFORMATION,
        _ACL_SIZE_INFORMATION_STRUCT,
        _DACL_SECURITY_INFORMATION,
        _FILE_READ_ATTRIBUTES,
        _FORBIDDEN_WELL_KNOWN_SDDLS,
        _OWNER_SECURITY_INFORMATION,
        _READ_CONTROL,
        _SE_DACL_PRESENT,
        _SE_FILE_OBJECT,
        SecurityBoundaryError,
        _check_handle_type_and_reparse,
        _open_security_handle,
        _sid_equal,
        _well_known_sid_bytes,
        current_user_sid,
    )

    owned_handle = None
    if isinstance(path_or_fd, int):
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(path_or_fd))
    else:
        p = Path(path_or_fd)
        if has_reparse_point_ancestor(p):
            raise SecurityBoundaryError(f"{label} ancestor contains a reparse point")
        owned_handle = _open_security_handle(
            p, desired_access=_READ_CONTROL | _FILE_READ_ATTRIBUTES, is_dir=is_dir
        )
        handle = owned_handle

    sd = ctypes.c_void_p()
    try:
        _check_handle_type_and_reparse(handle, is_dir=is_dir, label=label, check_nlink=True)
        owner_sid = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        rc = _adv32.GetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_sid),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        if rc != 0:
            raise ctypes.WinError(rc)
        user_sid = current_user_sid()
        if not owner_sid.value or not _sid_equal(owner_sid, user_sid):
            raise SecurityBoundaryError(f"{label} must be owned by the current user")
        control = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        if not _adv32.GetSecurityDescriptorControl(
            sd, ctypes.byref(control), ctypes.byref(revision)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not (control.value & _SE_DACL_PRESENT) or not dacl.value:
            raise SecurityBoundaryError(f"{label} must have an explicit non-NULL DACL")
        size_info = _ACL_SIZE_INFORMATION_STRUCT()
        if not _adv32.GetAclInformation(
            dacl, ctypes.byref(size_info), ctypes.sizeof(size_info), _ACL_SIZE_INFORMATION
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if size_info.AceCount < 1:
            raise SecurityBoundaryError(f"{label} DACL must grant current user access")
        forbidden = [_well_known_sid_bytes(sddl) for sddl in _FORBIDDEN_WELL_KNOWN_SDDLS]
        for idx in range(size_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not _adv32.GetAce(dacl, idx, ctypes.byref(ace_ptr)):
                raise ctypes.WinError(ctypes.get_last_error())
            header = ctypes.cast(ace_ptr, ctypes.POINTER(_ACE_HEADER)).contents
            if header.AceType != _ACCESS_ALLOWED_ACE_TYPE:
                raise SecurityBoundaryError(f"{label} DACL contains non-allow ACE")
            ace_sid = ctypes.c_void_p(ace_ptr.value + 8)
            for bad_sid in forbidden:
                if _sid_equal(ace_sid, bad_sid):
                    raise SecurityBoundaryError(f"{label} DACL grants access to a forbidden SID")
            if not _sid_equal(ace_sid, user_sid) and not any(
                _sid_equal(ace_sid, allowed_sid) for allowed_sid in allowed
            ):
                raise SecurityBoundaryError(f"{label} DACL grants access to a non-owner SID")
    finally:
        if sd.value:
            _k32.LocalFree(sd)
        if owned_handle is not None:
            _k32.CloseHandle(owned_handle)


def _query_final_name(handle, flags: int) -> str | None:
    buf_len = 512
    while True:
        buf = ctypes.create_unicode_buffer(buf_len)
        res = int(_k32.GetFinalPathNameByHandleW(handle, buf, buf_len, flags))
        if res == 0:
            err = ctypes.get_last_error()
            if flags == 0 and err == 5:  # ERROR_ACCESS_DENIED (MountPointManager in AppContainer)
                return None
            raise ctypes.WinError(err)
        if res < buf_len:
            return buf.value
        buf_len = res + 1


def _final_path_for_handle(
    handle,
    *,
    expected_drive: str | None = None,
    allow_dos: bool = True,
) -> Path:
    """Resolve canonical local DOS path from an open Win32 handle inside or outside AppContainer."""
    from core.platform.fs import has_reparse_point_ancestor, is_reparse_point

    resolved: str | None = None
    if allow_dos:
        raw = _query_final_name(handle, 0)  # VOLUME_NAME_DOS
        if raw is not None:
            if raw.startswith("\\\\?\\UNC\\"):
                raise ValueError("UNC paths are not allowed in sandbox resolution")
            if raw.startswith("\\\\?\\"):
                raw = raw[4:]
            resolved = raw

    if resolved is None:
        nt_path = _query_final_name(handle, 2)  # VOLUME_NAME_NT
        if nt_path:
            nt_low = nt_path.lower()
            mask = int(_k32.GetLogicalDrives())
            best_len = 0
            best_path: str | None = None
            for i in range(26):
                if not (mask & (1 << i)):
                    continue
                drive = f"{chr(65 + i)}:"
                dbuf = ctypes.create_unicode_buffer(1024)
                if _k32.QueryDosDeviceW(drive, dbuf, 1024):
                    dev = dbuf.value
                    prefix = f"{dev}\\".lower()
                    if dev and nt_low.startswith(prefix) and len(dev) > best_len:
                        best_len = len(dev)
                        best_path = f"{drive}{nt_path[len(dev) :]}"
            resolved = best_path

        if resolved is None and expected_drive:
            rel = _query_final_name(handle, 4)  # VOLUME_NAME_NONE
            if rel and rel.startswith("\\"):
                resolved = f"{expected_drive}{rel}"

    if not resolved:
        raise PermissionError(5, "Unable to resolve final path for handle")

    result = Path(resolved)
    if is_reparse_point(result) or has_reparse_point_ancestor(result):
        raise ValueError(f"Sandbox path must not traverse reparse points: {result}")
    return result


def final_path_for_fd(fd: int, *, expected_drive: str | None = None) -> Path:
    """Resolve canonical local path for an open Windows CRT file descriptor."""
    import msvcrt

    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    return _final_path_for_handle(handle, expected_drive=expected_drive)


def resolve_sandbox_path(path: Path | str, *, strict: bool = True) -> Path:
    """Resolve path safely inside Windows AppContainer where VOLUME_NAME_DOS may return WinError 5."""
    p = Path(path)
    if not IS_WINDOWS:
        return p.resolve(strict=strict)
    try:
        return p.resolve(strict=strict)
    except PermissionError as exc:
        if getattr(exc, "winerror", None) != 5 or current_appcontainer_sid() is None:
            raise
    from core.platform.fs import (
        _FILE_ATTRIBUTE_REPARSE_POINT,
        _FILE_OPEN_REPARSE_POINT,
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_ALL,
        _SYNCHRONIZE,
        _handle_tag_info,
        has_reparse_point_ancestor,
        is_reparse_point,
    )

    abs_p = Path(os.path.abspath(p))
    if is_reparse_point(abs_p) or has_reparse_point_ancestor(abs_p):
        raise ValueError(f"Sandbox path must not traverse reparse points: {abs_p}")
    if not strict:
        return abs_p
    handle = _k32.CreateFileW(
        str(abs_p),
        _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        0x02000000 | _FILE_OPEN_REPARSE_POINT,  # FILE_FLAG_BACKUP_SEMANTICS | OPEN_REPARSE_POINT
        None,
    )
    if handle == _INVALID_HANDLE or handle is None:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        tag = _handle_tag_info(wintypes.HANDLE(handle))
        if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Sandbox path must not be a reparse point: {abs_p}")
        drive = os.path.splitdrive(str(abs_p))[0] or None
        return _final_path_for_handle(wintypes.HANDLE(handle), expected_drive=drive)
    finally:
        _k32.CloseHandle(wintypes.HANDLE(handle))


def open_sandbox_nofollow(path: Path | str, flags: int, *, share_for_replace: bool = True) -> int:
    """No-follow file open that also works inside Windows AppContainer without reading C:\\."""
    from core.platform.fs import open_nofollow

    if not IS_WINDOWS or current_appcontainer_sid() is None:
        return open_nofollow(path, flags, 0o600, share_for_replace=share_for_replace)

    import msvcrt

    from core.platform.fs import (
        _FILE_ATTRIBUTE_DIRECTORY,
        _FILE_ATTRIBUTE_REPARSE_POINT,
        _FILE_CREATE,
        _FILE_GENERIC_READ,
        _FILE_GENERIC_WRITE,
        _FILE_LIST_DIRECTORY,
        _FILE_NON_DIRECTORY_FILE,
        _FILE_OPEN,
        _FILE_OPEN_REPARSE_POINT,
        _FILE_READ_ATTRIBUTES,
        _FILE_SHARE_ALL,
        _FILE_SHARE_READ,
        _FILE_SYNCHRONOUS_IO_NONALERT,
        _SYNCHRONIZE,
        UnsafePathError,
        _handle_tag_info,
        _nt_open_handle,
        has_reparse_point_ancestor,
    )

    p = Path(os.path.abspath(path))
    if has_reparse_point_ancestor(p.parent):
        raise UnsafePathError(f"Reparse point rejected in ancestor path: {p.parent}")
    parent_h = _k32.CreateFileW(
        str(p.parent),
        _FILE_LIST_DIRECTORY | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        0x02000000 | _FILE_OPEN_REPARSE_POINT,  # FILE_FLAG_BACKUP_SEMANTICS | OPEN_REPARSE_POINT
        None,
    )
    if parent_h == _INVALID_HANDLE or parent_h is None:
        raise ctypes.WinError(ctypes.get_last_error())
    leaf_h = None
    try:
        ptag = _handle_tag_info(wintypes.HANDLE(parent_h))
        if ptag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafePathError(f"Reparse point rejected in parent directory: {p.parent}")
        if not (ptag.FileAttributes & _FILE_ATTRIBUTE_DIRECTORY):
            raise NotADirectoryError(f"Not a directory: {p.parent}")
        accmode = flags & 3
        if accmode == os.O_RDONLY:
            desired = _FILE_GENERIC_READ | _SYNCHRONIZE
            crt_flags = os.O_RDONLY | os.O_BINARY
        elif accmode == os.O_WRONLY:
            desired = _FILE_GENERIC_WRITE | _FILE_READ_ATTRIBUTES | _SYNCHRONIZE
            crt_flags = os.O_WRONLY | os.O_BINARY
        else:
            desired = _FILE_GENERIC_READ | _FILE_GENERIC_WRITE | _SYNCHRONIZE
            crt_flags = os.O_RDWR | os.O_BINARY
        disp = (
            _FILE_CREATE
            if (flags & (os.O_CREAT | os.O_EXCL)) == (os.O_CREAT | os.O_EXCL)
            else _FILE_OPEN
        )
        share = _FILE_SHARE_ALL if share_for_replace else _FILE_SHARE_READ
        leaf_h, _ = _nt_open_handle(
            p.name,
            root_handle=wintypes.HANDLE(parent_h),
            desired_access=desired,
            share_access=share,
            create_disposition=disp,
            create_options=(
                _FILE_NON_DIRECTORY_FILE | _FILE_SYNCHRONOUS_IO_NONALERT | _FILE_OPEN_REPARSE_POINT
            ),
        )
        ltag = _handle_tag_info(leaf_h)
        if ltag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafePathError(f"Reparse point rejected at leaf: {p}")
        if ltag.FileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
            raise IsADirectoryError(f"Path is a directory: {p}")
        fd = msvcrt.open_osfhandle(int(leaf_h.value), crt_flags)
        leaf_h = None
        return fd
    finally:
        if leaf_h is not None:
            _k32.CloseHandle(leaf_h)
        _k32.CloseHandle(wintypes.HANDLE(parent_h))


def peer_pid(connection, expected_pid):
    if IS_WINDOWS:
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetNamedPipeClientProcessId.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.ULONG),
        ]
        k32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
        handle = int(connection)
        cpid = wintypes.ULONG(0)
        if not k32.GetNamedPipeClientProcessId(wintypes.HANDLE(handle), ctypes.byref(cpid)):
            raise ValueError("Whistle IPC peer identity unavailable")
        if int(cpid.value) != expected_pid:
            raise ValueError("Whistle IPC peer does not match the owned process")
        return int(cpid.value)
    pid, uid, _gid = struct.unpack(
        "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    )
    if pid != expected_pid or uid != os.geteuid():
        raise ValueError("Whistle IPC peer does not match the owned process")
    return pid


if IS_WINDOWS:
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _PIPE_ACCESS_DUPLEX = 0x00000003
    _FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
    _PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
    _ERROR_PIPE_CONNECTED = 535
    _ERROR_BROKEN_PIPE = 109
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _OPEN_EXISTING = 3
    _FILE_SQOS_IDENTIFICATION = (
        0x00100000 | 0x00010000
    )  # SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION
    _FILE_ALL_ACCESS = 0x001F01FF

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    _k32.GetCurrentProcess.argtypes = []
    _k32.GetCurrentProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _k32.CancelIoEx.restype = wintypes.BOOL
    _k32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _k32.CreateNamedPipeW.restype = wintypes.HANDLE
    _k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _k32.ConnectNamedPipe.restype = wintypes.BOOL
    _k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _k32.DisconnectNamedPipe.restype = wintypes.BOOL
    _k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _k32.FlushFileBuffers.restype = wintypes.BOOL
    _k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _k32.ReadFile.restype = wintypes.BOOL
    _k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _k32.WriteFile.restype = wintypes.BOOL
    _k32.GetNamedPipeClientProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    _k32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    _k32.GetNamedPipeServerProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
    _k32.GetNamedPipeServerProcessId.restype = wintypes.BOOL
    _k32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _k32.GetLogicalDrives.argtypes = []
    _k32.GetLogicalDrives.restype = wintypes.DWORD
    _k32.QueryDosDeviceW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    _k32.QueryDosDeviceW.restype = wintypes.DWORD
    _k32.GetAppContainerNamedObjectPath.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.ULONG),
    ]
    _k32.GetAppContainerNamedObjectPath.restype = wintypes.BOOL
    _k32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    _k32.ProcessIdToSessionId.restype = wintypes.BOOL

    _adv32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _adv32.OpenProcessToken.restype = wintypes.BOOL
    _adv32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _adv32.GetTokenInformation.restype = wintypes.BOOL
    _adv32.GetLengthSid.argtypes = [ctypes.c_void_p]
    _adv32.GetLengthSid.restype = wintypes.DWORD
    _adv32.InitializeSecurityDescriptor.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _adv32.InitializeSecurityDescriptor.restype = wintypes.BOOL
    _adv32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    _adv32.InitializeAcl.restype = wintypes.BOOL
    _adv32.AddAccessAllowedAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _adv32.AddAccessAllowedAce.restype = wintypes.BOOL
    _adv32.SetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        ctypes.c_void_p,
        wintypes.BOOL,
    ]
    _adv32.SetSecurityDescriptorDacl.restype = wintypes.BOOL

    def current_appcontainer_sid() -> bytes | None:
        tok = wintypes.HANDLE()
        if not _adv32.OpenProcessToken(_k32.GetCurrentProcess(), 0x0008, ctypes.byref(tok)):
            return None
        try:
            is_ac = wintypes.DWORD(0)
            ret = wintypes.DWORD(0)
            if (
                not _adv32.GetTokenInformation(tok, 29, ctypes.byref(is_ac), 4, ctypes.byref(ret))
                or is_ac.value != 1
            ):
                return None
            need = wintypes.DWORD(0)
            _adv32.GetTokenInformation(tok, 31, None, 0, ctypes.byref(need))
            if need.value == 0:
                return None
            buf = ctypes.create_string_buffer(need.value)
            if not _adv32.GetTokenInformation(tok, 31, buf, need.value, ctypes.byref(need)):
                return None
            sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents
            if not sid_ptr:
                return None
            sid_len = _adv32.GetLengthSid(sid_ptr)
            return ctypes.string_at(sid_ptr, sid_len)
        finally:
            _k32.CloseHandle(tok)

    def appcontainer_named_object_path(ac_sid: bytes) -> str:
        sid_buf = ctypes.create_string_buffer(ac_sid, len(ac_sid))
        need = wintypes.ULONG(0)
        _k32.GetAppContainerNamedObjectPath(
            None, ctypes.byref(sid_buf), 0, None, ctypes.byref(need)
        )
        if need.value == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_unicode_buffer(need.value)
        if not _k32.GetAppContainerNamedObjectPath(
            None, ctypes.byref(sid_buf), need.value, buf, ctypes.byref(need)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return buf.value

    def pipe_name_server(pid: int, prefix: str = "kinaiya-whistle") -> str:
        if current_appcontainer_sid() is not None:
            return rf"\\.\pipe\LOCAL\{prefix}-{pid}"
        return rf"\\.\pipe\{prefix}-{pid}"

    def pipe_name_client(pid: int, ac_sid: bytes | None, prefix: str = "kinaiya-whistle") -> str:
        if ac_sid is None:
            return rf"\\.\pipe\{prefix}-{pid}"
        sess = wintypes.DWORD(0)
        if not _k32.ProcessIdToSessionId(pid, ctypes.byref(sess)):
            raise ctypes.WinError(ctypes.get_last_error())
        ac_path = appcontainer_named_object_path(ac_sid)
        return rf"\\.\pipe\Sessions\{sess.value}\{ac_path}\{prefix}-{pid}"

    def create_owner_named_pipe(pipe_name: str, *, allow_sid: bytes | None = None) -> int:
        from core.platform.security import current_user_sid

        sids = [current_user_sid()]
        ac_sid = allow_sid or current_appcontainer_sid()
        if ac_sid is not None and ac_sid not in sids:
            sids.append(ac_sid)

        sd = ctypes.create_string_buffer(64)
        if not _adv32.InitializeSecurityDescriptor(sd, 1):
            raise ctypes.WinError(ctypes.get_last_error())
        acl_size = 64 + sum(16 + len(s) for s in sids)
        acl = ctypes.create_string_buffer(acl_size)
        if not _adv32.InitializeAcl(acl, acl_size, 2):
            raise ctypes.WinError(ctypes.get_last_error())
        for raw_sid in sids:
            sbuf = ctypes.create_string_buffer(raw_sid, len(raw_sid))
            if not _adv32.AddAccessAllowedAce(acl, 2, _FILE_ALL_ACCESS, ctypes.byref(sbuf)):
                raise ctypes.WinError(ctypes.get_last_error())
        if not _adv32.SetSecurityDescriptorDacl(sd, True, acl, False):
            raise ctypes.WinError(ctypes.get_last_error())
        sa = _SECURITY_ATTRIBUTES(
            nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
            lpSecurityDescriptor=ctypes.cast(sd, ctypes.c_void_p),
            bInheritHandle=False,
        )
        handle = _k32.CreateNamedPipeW(
            pipe_name,
            _PIPE_ACCESS_DUPLEX | _FILE_FLAG_FIRST_PIPE_INSTANCE,
            _PIPE_REJECT_REMOTE_CLIENTS,
            1,
            MAX_RESPONSE_BYTES,
            MAX_CONTROL_BYTES,
            0,
            ctypes.byref(sa),
        )
        if handle == _INVALID_HANDLE or handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(handle)

    def accept_named_pipe(pipe_handle: int, expected_client_pid: int) -> None:
        h = wintypes.HANDLE(pipe_handle)
        if not _k32.ConnectNamedPipe(h, None):
            err = ctypes.get_last_error()
            if err != _ERROR_PIPE_CONNECTED:
                raise ctypes.WinError(err)
        cpid = wintypes.ULONG(0)
        if not _k32.GetNamedPipeClientProcessId(h, ctypes.byref(cpid)):
            _k32.DisconnectNamedPipe(h)
            raise ValueError("Whistle IPC peer identity unavailable")
        if int(cpid.value) != expected_client_pid:
            _k32.DisconnectNamedPipe(h)
            raise ValueError("Whistle IPC peer does not match the owned process")

    def disconnect_named_pipe(pipe_handle: int) -> None:
        h = wintypes.HANDLE(pipe_handle)
        _k32.FlushFileBuffers(h)
        _k32.DisconnectNamedPipe(h)

    def connect_owner_named_pipe(
        pipe_name: str, expected_server_pid: int, *, timeout_s: float = 2.0
    ) -> int:
        deadline = time.monotonic() + timeout_s
        while True:
            handle = _k32.CreateFileW(
                pipe_name,
                _GENERIC_READ | _GENERIC_WRITE,
                0,
                None,
                _OPEN_EXISTING,
                _FILE_SQOS_IDENTIFICATION,
                None,
            )
            if handle != _INVALID_HANDLE and handle is not None:
                h = wintypes.HANDLE(handle)
                spid = wintypes.ULONG(0)
                if not _k32.GetNamedPipeServerProcessId(h, ctypes.byref(spid)):
                    _k32.CloseHandle(h)
                    raise ValueError("Whistle IPC server identity unavailable")
                if int(spid.value) != expected_server_pid:
                    _k32.CloseHandle(h)
                    raise ValueError("Whistle IPC server does not match the owned process")
                return int(handle)
            err = ctypes.get_last_error()
            if time.monotonic() >= deadline:
                raise ctypes.WinError(err)
            time.sleep(0.02)

    def close_named_pipe(handle: int | None) -> None:
        if handle:
            _k32.CloseHandle(wintypes.HANDLE(handle))

    def _read_exact_handle(handle: int, count: int) -> bytes:
        result = bytearray()
        h = wintypes.HANDLE(handle)
        while len(result) < count:
            need = count - len(result)
            buf = ctypes.create_string_buffer(need)
            nread = wintypes.DWORD(0)
            ok = _k32.ReadFile(h, buf, need, ctypes.byref(nread), None)
            if not ok or nread.value == 0:
                raise EOFError("Whistle IPC closed")
            result.extend(buf.raw[: nread.value])
        return bytes(result)

    def read_frame_handle(handle: int, limit: int) -> bytes:
        size = struct.unpack("!I", _read_exact_handle(handle, 4))[0]
        if not 1 <= size <= limit:
            raise ValueError("Whistle IPC frame exceeds its bound")
        return _read_exact_handle(handle, size)

    def write_frame_handle(handle: int, raw: bytes, limit: int) -> None:
        if not isinstance(raw, bytes) or not 1 <= len(raw) <= limit:
            raise ValueError("Whistle IPC frame exceeds its bound")
        payload = struct.pack("!I", len(raw)) + raw
        h = wintypes.HANDLE(handle)
        offset = 0
        while offset < len(payload):
            chunk = payload[offset : offset + 65536]
            buf = ctypes.create_string_buffer(chunk, len(chunk))
            written = wintypes.DWORD(0)
            if (
                not _k32.WriteFile(h, buf, len(chunk), ctypes.byref(written), None)
                or written.value == 0
            ):
                raise EOFError("Whistle IPC closed")
            offset += int(written.value)

    class Win32PipeStream:
        """Asyncio-compatible framed Named Pipe reader/writer adapter."""

        def __init__(self, handle: int) -> None:
            self.handle: int | None = handle
            self._closed = False
            self._io_cond = threading.Condition()
            self._active_io = 0

        def _io_call(self, fn, *args):
            with self._io_cond:
                if self._closed or self.handle is None:
                    raise EOFError("Whistle IPC closed")
                h = self.handle
                self._active_io += 1
            try:
                return fn(h, *args)
            finally:
                close_h = None
                with self._io_cond:
                    self._active_io -= 1
                    if self._closed and self._active_io == 0 and self.handle is not None:
                        close_h, self.handle = self.handle, None
                    self._io_cond.notify_all()
                if close_h is not None:
                    close_named_pipe(close_h)

        async def read_frame(self, limit: int) -> bytes:
            return await asyncio.to_thread(self._io_call, read_frame_handle, limit)

        async def write_frame(self, raw: bytes, limit: int) -> None:
            await asyncio.to_thread(self._io_call, write_frame_handle, raw, limit)

        async def read(self, count: int = 1) -> bytes:
            def _read_some(handle: int, n: int) -> bytes:
                h = wintypes.HANDLE(handle)
                buf = ctypes.create_string_buffer(n)
                nread = wintypes.DWORD(0)
                ok = _k32.ReadFile(h, buf, n, ctypes.byref(nread), None)
                if not ok or nread.value == 0:
                    return b""
                return buf.raw[: nread.value]

            try:
                return await asyncio.to_thread(self._io_call, _read_some, count)
            except EOFError:
                return b""

        def close(self) -> None:
            close_h = None
            cancel_h = None
            with self._io_cond:
                if self._closed:
                    return
                self._closed = True
                if self.handle is not None:
                    cancel_h = self.handle
                    if self._active_io == 0:
                        close_h, self.handle = self.handle, None
            if cancel_h is not None:
                _k32.CancelIoEx(wintypes.HANDLE(cancel_h), None)
            if close_h is not None:
                close_named_pipe(close_h)

        async def wait_closed(self) -> None:
            def _wait() -> None:
                close_h = None
                with self._io_cond:
                    while self._active_io > 0:
                        self._io_cond.wait(timeout=0.05)
                    if self.handle is not None:
                        close_h, self.handle = self.handle, None
                if close_h is not None:
                    close_named_pipe(close_h)

            await asyncio.to_thread(_wait)


def token(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise JsonProtocolError("duplicate_key")
        result[key] = value
    return result


def decode_json(raw, limit=MAX_CONTROL_BYTES):
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= limit:
        raise JsonProtocolError("size_limit")

    def invalid(value):
        raise JsonProtocolError("non_finite")

    try:
        result = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=invalid)
    except RecursionError as exc:
        raise JsonProtocolError("nesting_limit") from exc
    if not isinstance(result, dict):
        raise JsonProtocolError("not_object")
    return result


def encode_json(value, limit=MAX_CONTROL_BYTES):
    raw = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
    if not 1 <= len(raw) <= limit:
        raise ValueError("Whistle IPC message exceeds its bound")
    return raw


def _read_exact(fd, count):
    result = bytearray()
    while len(result) < count:
        chunk = os.read(fd, count - len(result))
        if not chunk:
            raise EOFError("Whistle IPC closed")
        result.extend(chunk)
    return bytes(result)


def read_frame(fd, limit):
    size = struct.unpack("!I", _read_exact(fd, 4))[0]
    if not 1 <= size <= limit:
        raise ValueError("Whistle IPC frame exceeds its bound")
    return _read_exact(fd, size)


def write_frame(fd, raw, limit):
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= limit:
        raise ValueError("Whistle IPC frame exceeds its bound")
    view = memoryview(struct.pack("!I", len(raw)) + raw)
    while view:
        sent = os.write(fd, view)
        if sent <= 0:
            raise EOFError("Whistle IPC closed")
        view = view[sent:]


async def receive_frame(reader, limit):
    if IS_WINDOWS and hasattr(reader, "read_frame"):
        return await reader.read_frame(limit)
    size = struct.unpack("!I", await reader.readexactly(4))[0]
    if not 1 <= size <= limit:
        raise ValueError("Whistle IPC frame exceeds its bound")
    return await reader.readexactly(size)


async def send_frame(writer, raw, limit):
    if IS_WINDOWS and hasattr(writer, "write_frame"):
        await writer.write_frame(raw, limit)
        return
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= limit:
        raise ValueError("Whistle IPC frame exceeds its bound")
    writer.write(struct.pack("!I", len(raw)))
    writer.write(raw)
    await writer.drain()

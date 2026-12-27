"""Cross-platform no-follow, reparse-safe, and canonical-path filesystem primitives."""

from __future__ import annotations

import ctypes
import errno
import os
import random
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"
_ORIGINAL_OS_REPLACE = os.replace

_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_WINDOWS_INVALID_CHARS = frozenset('<>:"|?*')


class UnsafePathError(PermissionError):
    """Raised when a path violates symlink/reparse/canonicalization/Windows safety checks."""


if IS_WINDOWS:
    import msvcrt
    from ctypes import wintypes

    _ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _OBJ_CASE_INSENSITIVE = 0x00000040
    _SYNCHRONIZE = 0x00100000
    _READ_CONTROL = 0x00020000
    _WRITE_DAC = 0x00040000
    _WRITE_OWNER = 0x00080000
    _FILE_READ_ATTRIBUTES = 0x0080
    _FILE_LIST_DIRECTORY = 0x0001
    _FILE_GENERIC_READ = 0x00120089
    _FILE_GENERIC_WRITE = 0x00120116

    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _FILE_SHARE_ALL = _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE

    _FILE_OPEN = 1
    _FILE_CREATE = 2
    _FILE_OPEN_IF = 3
    _OPEN_EXISTING = 3
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

    _FILE_DIRECTORY_FILE = 0x00000001
    _FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
    _FILE_NON_DIRECTORY_FILE = 0x00000040
    _FILE_OPEN_REPARSE_POINT = 0x00200000

    _FILE_ATTRIBUTE_DIRECTORY = 0x0010
    _FILE_ATTRIBUTE_NORMAL = 0x0080
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    _IO_REPARSE_TAG_AF_UNIX = 0x80000023

    _FILE_STANDARD_INFO = 1
    _FILE_DISPOSITION_INFO = 4
    _FILE_END_OF_FILE_INFO = 6
    _FILE_ATTRIBUTE_TAG_INFO = 9
    _FILE_ID_INFO = 18
    _FILE_RENAME_INFO_EX = 22

    _DELETE = 0x00010000
    _FILE_RENAME_FLAG_REPLACE_IF_EXISTS = 0x00000001
    _FILE_RENAME_FLAG_POSIX_SEMANTICS = 0x00000002
    _FILE_RENAME_FLAG_IGNORE_READONLY_ATTRIBUTE = 0x00000040
    _ERROR_INVALID_FUNCTION = 1
    _ERROR_FILE_NOT_FOUND = 2
    _ERROR_PATH_NOT_FOUND = 3
    _ERROR_ACCESS_DENIED = 5
    _ERROR_NOT_SUPPORTED = 50
    _ERROR_INVALID_PARAMETER = 87
    _ERROR_DELETE_PENDING = 303

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    _VOLUME_NAME_DOS = 0x0

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    class _OBJECT_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.ULONG),
            ("RootDirectory", wintypes.HANDLE),
            ("ObjectName", ctypes.POINTER(_UNICODE_STRING)),
            ("Attributes", wintypes.ULONG),
            ("SecurityDescriptor", ctypes.c_void_p),
            ("SecurityQualityOfService", ctypes.c_void_p),
        ]

    class _IO_STATUS_BLOCK(ctypes.Structure):
        _fields_ = [
            ("Status", ctypes.c_long),
            ("Information", ctypes.c_size_t),
        ]

    class _FILE_ID_INFO_STRUCT(ctypes.Structure):
        _fields_ = [
            ("VolumeSerialNumber", ctypes.c_uint64),
            ("FileId", ctypes.c_ubyte * 16),
        ]

    class _FILE_ATTRIBUTE_TAG_INFO_STRUCT(ctypes.Structure):
        _fields_ = [
            ("FileAttributes", wintypes.DWORD),
            ("ReparseTag", wintypes.DWORD),
        ]

    class _FILE_STANDARD_INFO_STRUCT(ctypes.Structure):
        _fields_ = [
            ("AllocationSize", ctypes.c_int64),
            ("EndOfFile", ctypes.c_int64),
            ("NumberOfLinks", wintypes.DWORD),
            ("DeletePending", wintypes.BOOLEAN),
            ("Directory", wintypes.BOOLEAN),
        ]

    class _FILE_END_OF_FILE_INFO_STRUCT(ctypes.Structure):
        _fields_ = [("EndOfFile", ctypes.c_int64)]

    class _FILE_DISPOSITION_INFO_STRUCT(ctypes.Structure):
        _fields_ = [("DeleteFile", wintypes.BOOLEAN)]

    def _posix_rename_win32(src_path: Path, dst_path: Path) -> bool:
        """Replace dst_path with src_path using NTFS FileRenameInfoEx POSIX semantics."""
        src_handle = _kernel32.CreateFileW(
            str(src_path),
            _DELETE | _SYNCHRONIZE | _FILE_READ_ATTRIBUTES,
            _FILE_SHARE_ALL,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if src_handle == _INVALID_HANDLE_VALUE or src_handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            tag = _handle_tag_info(src_handle)
            if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise UnsafePathError("Refusing atomic replace of a reparse point")
            dst_str = str(dst_path)
            name_bytes = dst_str.encode("utf-16-le")

            class _FILE_RENAME_INFO_EX_BUF(ctypes.Structure):
                _fields_ = [
                    ("Flags", wintypes.DWORD),
                    ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD),
                    ("FileName", ctypes.c_ubyte * (len(name_bytes) + 2)),
                ]

            info = _FILE_RENAME_INFO_EX_BUF()
            info.Flags = (
                _FILE_RENAME_FLAG_REPLACE_IF_EXISTS
                | _FILE_RENAME_FLAG_POSIX_SEMANTICS
                | _FILE_RENAME_FLAG_IGNORE_READONLY_ATTRIBUTE
            )
            info.RootDirectory = None
            info.FileNameLength = len(name_bytes)
            ctypes.memmove(info.FileName, name_bytes, len(name_bytes))
            total_size = _FILE_RENAME_INFO_EX_BUF.FileName.offset + len(name_bytes) + 2
            if not _kernel32.SetFileInformationByHandle(
                src_handle, _FILE_RENAME_INFO_EX, ctypes.byref(info), total_size
            ):
                err = ctypes.get_last_error()
                if err in (_ERROR_NOT_SUPPORTED, _ERROR_INVALID_PARAMETER, _ERROR_INVALID_FUNCTION):
                    return False
                raise ctypes.WinError(err)
            return True
        finally:
            _kernel32.CloseHandle(src_handle)

    class _WIN32_FIND_DATAW(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("dwReserved0", wintypes.DWORD),
            ("dwReserved1", wintypes.DWORD),
            ("cFileName", wintypes.WCHAR * 260),
            ("cAlternateFileName", wintypes.WCHAR * 14),
        ]

    _ntdll.NtCreateFile.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.ULONG,
        ctypes.POINTER(_OBJECT_ATTRIBUTES),
        ctypes.POINTER(_IO_STATUS_BLOCK),
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
    ]
    _ntdll.NtCreateFile.restype = ctypes.c_long
    _ntdll.RtlNtStatusToDosError.argtypes = [ctypes.c_long]
    _ntdll.RtlNtStatusToDosError.restype = wintypes.ULONG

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
    _kernel32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    _kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    _kernel32.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_WIN32_FIND_DATAW)]
    _kernel32.FindFirstFileW.restype = wintypes.HANDLE
    _kernel32.FindClose.argtypes = [wintypes.HANDLE]
    _kernel32.FindClose.restype = wintypes.BOOL
    _kernel32.GetDiskFreeSpaceExW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    _kernel32.GetDiskFreeSpaceExW.restype = wintypes.BOOL

    def _raise_ntstatus(status: int) -> None:
        winerr = _ntdll.RtlNtStatusToDosError(status)
        raise ctypes.WinError(winerr)

    def _handle_final_path(handle: wintypes.HANDLE) -> str:
        buf_len = 512
        while True:
            buf = ctypes.create_unicode_buffer(buf_len)
            res = _kernel32.GetFinalPathNameByHandleW(handle, buf, buf_len, _VOLUME_NAME_DOS)
            if res == 0:
                raise ctypes.WinError(ctypes.get_last_error())
            if res < buf_len:
                text = buf.value
                if text.startswith("\\\\?\\UNC\\"):
                    raise UnsafePathError("UNC paths are not allowed")
                if text.startswith("\\\\?\\"):
                    text = text[4:]
                return text
            buf_len = res + 1

    def _handle_tag_info(handle: wintypes.HANDLE) -> _FILE_ATTRIBUTE_TAG_INFO_STRUCT:
        tag = _FILE_ATTRIBUTE_TAG_INFO_STRUCT()
        if not _kernel32.GetFileInformationByHandleEx(
            handle, _FILE_ATTRIBUTE_TAG_INFO, ctypes.byref(tag), ctypes.sizeof(tag)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return tag

    def _handle_standard_info(handle: wintypes.HANDLE) -> _FILE_STANDARD_INFO_STRUCT:
        std = _FILE_STANDARD_INFO_STRUCT()
        if not _kernel32.GetFileInformationByHandleEx(
            handle, _FILE_STANDARD_INFO, ctypes.byref(std), ctypes.sizeof(std)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return std

    def _nt_open_handle(
        object_name: str,
        *,
        root_handle: wintypes.HANDLE | None,
        desired_access: int,
        share_access: int,
        create_disposition: int,
        create_options: int,
    ) -> tuple[wintypes.HANDLE, int]:
        us = _UNICODE_STRING()
        us.Buffer = object_name
        byte_len = len(object_name.encode("utf-16-le"))
        us.Length = byte_len
        us.MaximumLength = byte_len + 2
        oa = _OBJECT_ATTRIBUTES()
        oa.Length = ctypes.sizeof(_OBJECT_ATTRIBUTES)
        oa.RootDirectory = root_handle
        oa.ObjectName = ctypes.pointer(us)
        oa.Attributes = _OBJ_CASE_INSENSITIVE
        oa.SecurityDescriptor = None
        oa.SecurityQualityOfService = None
        iosb = _IO_STATUS_BLOCK()
        handle = wintypes.HANDLE()
        status = _ntdll.NtCreateFile(
            ctypes.byref(handle),
            desired_access,
            ctypes.byref(oa),
            ctypes.byref(iosb),
            None,
            _FILE_ATTRIBUTE_NORMAL,
            share_access,
            create_disposition,
            create_options,
            None,
            0,
        )
        if status < 0:
            _raise_ntstatus(status)
        return handle, int(iosb.Information)

    def _split_dos_path(path_str: str) -> tuple[str, list[str]]:
        drive, rest = os.path.splitdrive(path_str)
        if not drive or len(drive) != 2 or drive[1] != ":":
            raise UnsafePathError(f"Expected local drive path, got: {path_str!r}")
        parts = [p for p in re.split(r"[\\/]+", rest) if p]
        return drive.upper(), parts

    def _assert_canonical_match(
        handle: wintypes.HANDLE,
        expected_drive: str,
        expected_parts: list[str],
    ) -> None:
        final = _handle_final_path(handle)
        final_drive, final_parts = _split_dos_path(final)
        if final_drive != expected_drive or final_parts != expected_parts:
            expected_rel = "\\".join(expected_parts)
            raise UnsafePathError(
                f"Path canonicalization mismatch (case or 8.3 alias): "
                f"requested {expected_drive}\\{expected_rel!r}, "
                f"resolved {final!r}"
            )


def validate_windows_component(name: str, *, allow_dot: bool = False) -> None:
    """Validate a single Windows path component against reserved names, ADS, and trailing chars."""
    if not isinstance(name, str) or not name:
        raise UnsafePathError("Empty path component")
    if "\x00" in name or "/" in name or "\\" in name:
        raise UnsafePathError(f"Invalid path separator or NUL in component: {name!r}")
    if any(ord(ch) < 32 or ch in _WINDOWS_INVALID_CHARS for ch in name):
        raise UnsafePathError(f"Disallowed character or ADS ':' in component: {name!r}")
    if name in (".", ".."):
        if allow_dot and name == ".":
            return
        raise UnsafePathError(f"Relative traversal component rejected: {name!r}")
    if name.endswith((".", " ")):
        raise UnsafePathError(f"Trailing dot or space rejected in component: {name!r}")
    stem = name.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_STEMS:
        raise UnsafePathError(f"DOS reserved device name rejected: {name!r}")


def validate_windows_path(path: Path | str, *, relative: bool = False) -> None:
    """Validate a full or relative Windows path before normalization can strip quirks."""
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw:
        raise UnsafePathError("Empty path")
    if "\x00" in raw:
        raise UnsafePathError("NUL byte in path")
    if raw.startswith(("\\\\", "//", "\\??\\", "\\\\?\\", "\\\\.\\")):
        raise UnsafePathError(f"UNC or device namespace path rejected: {raw!r}")
    if relative:
        if raw.startswith(("/", "\\")) or ":" in raw:
            raise UnsafePathError(f"Relative path must not specify drive, root, or ADS: {raw!r}")
        for seg in re.split(r"[\\/]+", raw.rstrip("\\/")):
            if seg == "":
                continue
            validate_windows_component(seg)
        return

    if len(raw) >= 2 and raw[1] == ":":
        if not raw[0].isascii() or not raw[0].isalpha():
            raise UnsafePathError(f"Invalid drive letter in path: {raw!r}")
        if len(raw) == 2 or raw[2] not in ("\\", "/"):
            raise UnsafePathError(f"Drive-relative path rejected: {raw!r}")
        remainder = raw[3:]
    else:
        if ":" in raw:
            raise UnsafePathError(f"Colon / ADS rejected in path: {raw!r}")
        remainder = raw

    if ":" in remainder:
        raise UnsafePathError(f"Alternate Data Stream ':' rejected in path: {raw!r}")

    segments = [seg for seg in re.split(r"[\\/]+", remainder) if seg]
    for seg in segments:
        if seg in (".", ".."):
            continue
        validate_windows_component(seg)


def is_reparse_point(path: Path | str, *, allow_af_unix: bool = False) -> bool:
    """Return True if path is a symlink (POSIX) or Windows reparse point (junction/symlink/alias)."""
    p = Path(path)
    if not IS_WINDOWS:
        return p.is_symlink()
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    if not (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
        return False
    if allow_af_unix:
        tag = getattr(st, "st_reparse_tag", 0)
        if tag == 0:
            find_data = _WIN32_FIND_DATAW()
            h_find = _kernel32.FindFirstFileW(str(p), ctypes.byref(find_data))
            if h_find != _INVALID_HANDLE_VALUE and h_find is not None:
                _kernel32.FindClose(h_find)
                tag = int(find_data.dwReserved0)
        if tag == _IO_REPARSE_TAG_AF_UNIX:
            return False
    return True


def has_reparse_point_ancestor(path: Path | str) -> bool:
    """Return True if path or any ancestor directory is a symlink/reparse point."""
    raw_path = Path(path)
    abs_path = Path(os.path.abspath(path))
    seen: set[Path] = set()
    for candidate in (raw_path, *raw_path.parents, abs_path, *abs_path.parents):
        if candidate in seen:
            continue
        seen.add(candidate)
        if is_reparse_point(candidate):
            return True
    return False


if IS_WINDOWS:

    def _walk_dir_handles(
        abs_path: str,
        *,
        include_leaf: bool,
    ) -> tuple[wintypes.HANDLE, str, list[str]]:
        drive, parts = _split_dos_path(abs_path)
        for p in parts:
            validate_windows_component(p)
        cur = None
        dir_parts = parts if include_leaf else parts[:-1]
        cur, _ = _nt_open_handle(
            f"\\??\\{drive}\\",
            root_handle=None,
            desired_access=_FILE_READ_ATTRIBUTES | _READ_CONTROL | _SYNCHRONIZE,
            share_access=_FILE_SHARE_ALL,
            create_disposition=_FILE_OPEN,
            create_options=_FILE_DIRECTORY_FILE
            | _FILE_SYNCHRONOUS_IO_NONALERT
            | _FILE_OPEN_REPARSE_POINT,
        )
        try:
            for part in dir_parts:
                nxt, _ = _nt_open_handle(
                    part,
                    root_handle=cur,
                    desired_access=_FILE_READ_ATTRIBUTES | _READ_CONTROL | _SYNCHRONIZE,
                    share_access=_FILE_SHARE_ALL,
                    create_disposition=_FILE_OPEN,
                    create_options=(
                        _FILE_DIRECTORY_FILE
                        | _FILE_SYNCHRONOUS_IO_NONALERT
                        | _FILE_OPEN_REPARSE_POINT
                    ),
                )
                _kernel32.CloseHandle(cur)
                cur = nxt
                tag = _handle_tag_info(cur)
                if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                    raise UnsafePathError(f"Reparse point rejected in directory path: {part!r}")
                if not (tag.FileAttributes & _FILE_ATTRIBUTE_DIRECTORY):
                    raise NotADirectoryError(f"Path component is not a directory: {part!r}")
            _assert_canonical_match(cur, drive, dir_parts)
            return cur, drive, parts
        except BaseException:
            if cur is not None:
                _kernel32.CloseHandle(cur)
            raise

    def _walk_rel_parent(
        root_fd: int,
        rel_str: str,
        *,
        include_leaf: bool,
    ) -> tuple[wintypes.HANDLE, bool, str, list[str], str]:
        root_handle = wintypes.HANDLE(msvcrt.get_osfhandle(root_fd))
        tag = _handle_tag_info(root_handle)
        if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafePathError("dir_fd refers to a reparse point")
        if not (tag.FileAttributes & _FILE_ATTRIBUTE_DIRECTORY):
            raise NotADirectoryError("dir_fd is not a directory")
        base_final = _handle_final_path(root_handle)
        base_drive, base_parts = _split_dos_path(base_final)
        rel_parts = [p for p in re.split(r"[\\/]+", rel_str) if p]
        if not rel_parts:
            raise UnsafePathError("Empty relative path")
        for p in rel_parts:
            validate_windows_component(p)
        walk_parts = rel_parts if include_leaf else rel_parts[:-1]
        cur = root_handle
        owns_cur = False
        try:
            for part in walk_parts:
                nxt, _ = _nt_open_handle(
                    part,
                    root_handle=cur,
                    desired_access=_FILE_READ_ATTRIBUTES | _READ_CONTROL | _SYNCHRONIZE,
                    share_access=_FILE_SHARE_ALL,
                    create_disposition=_FILE_OPEN,
                    create_options=(
                        _FILE_DIRECTORY_FILE
                        | _FILE_SYNCHRONOUS_IO_NONALERT
                        | _FILE_OPEN_REPARSE_POINT
                    ),
                )
                if owns_cur:
                    _kernel32.CloseHandle(cur)
                cur = nxt
                owns_cur = True
                ptag = _handle_tag_info(cur)
                if ptag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                    raise UnsafePathError(f"Reparse point rejected in relative path: {part!r}")
                if not (ptag.FileAttributes & _FILE_ATTRIBUTE_DIRECTORY):
                    raise NotADirectoryError(
                        f"Relative path component is not a directory: {part!r}"
                    )
            expected_parts = base_parts + walk_parts
            _assert_canonical_match(cur, base_drive, expected_parts)
            return cur, owns_cur, base_drive, base_parts + rel_parts, rel_parts[-1]
        except BaseException:
            if owns_cur:
                _kernel32.CloseHandle(cur)
            raise


def open_nofollow(
    path: Path | str,
    flags: int,
    mode: int = 0o600,
    *,
    dir_fd: int | None = None,
    share_for_replace: bool = True,
    allow_existing_hardlinks: bool = False,
) -> int:
    """Open a regular file without following symlinks, junctions, or Windows aliases."""
    if not IS_WINDOWS:
        return os.open(
            path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, mode, dir_fd=dir_fd
        )

    raw = os.fspath(path)
    if dir_fd is not None:
        validate_windows_path(raw, relative=True)
        parent_handle, owns_parent, expected_drive, expected_parts, leaf_name = _walk_rel_parent(
            dir_fd, raw, include_leaf=False
        )
    else:
        validate_windows_path(raw, relative=False)
        abs_str = os.path.abspath(raw)
        parent_handle, expected_drive, expected_parts = _walk_dir_handles(
            abs_str, include_leaf=False
        )
        owns_parent = True
        if not expected_parts:
            _kernel32.CloseHandle(parent_handle)
            raise UnsafePathError(f"Cannot open drive root as regular file: {raw!r}")
        leaf_name = expected_parts[-1]

    access_bits = flags & 3
    if access_bits == os.O_RDONLY:
        desired_access = _FILE_GENERIC_READ | _SYNCHRONIZE
        os_flags = os.O_RDONLY
    elif access_bits == os.O_WRONLY:
        desired_access = (
            _FILE_GENERIC_WRITE
            | _READ_CONTROL
            | _WRITE_DAC
            | _WRITE_OWNER
            | _FILE_READ_ATTRIBUTES
            | _SYNCHRONIZE
        )
        os_flags = os.O_WRONLY
    elif access_bits == os.O_RDWR:
        desired_access = (
            _FILE_GENERIC_READ | _FILE_GENERIC_WRITE | _WRITE_DAC | _WRITE_OWNER | _SYNCHRONIZE
        )
        os_flags = os.O_RDWR
    else:
        if owns_parent:
            _kernel32.CloseHandle(parent_handle)
        raise ValueError(f"Unsupported access mode in flags: {flags:#x}")

    if flags & os.O_APPEND:
        os_flags |= os.O_APPEND

    create_flag = bool(flags & os.O_CREAT)
    excl_flag = bool(flags & os.O_EXCL)
    trunc_flag = bool(flags & os.O_TRUNC)
    if create_flag and excl_flag:
        create_disposition = _FILE_CREATE
    elif create_flag:
        create_disposition = _FILE_OPEN_IF
    else:
        create_disposition = _FILE_OPEN

    share_access = _FILE_SHARE_ALL if share_for_replace else _FILE_SHARE_READ
    create_options = (
        _FILE_OPEN_REPARSE_POINT | _FILE_SYNCHRONOUS_IO_NONALERT | _FILE_NON_DIRECTORY_FILE
    )
    can_retry_replace = bool(
        share_for_replace and access_bits == os.O_RDONLY and not create_flag and not trunc_flag
    )
    base_attempts = 64 if can_retry_replace else 1
    max_attempts = 128 if can_retry_replace else 1

    def _retry_pause(attempt_idx: int) -> None:
        # Yield immediately first so an in-flight POSIX FileRenameInfoEx completes without
        # phase-locking onto a tight replacement loop; break multi-reader lockstep with jitter.
        if attempt_idx < 8:
            time.sleep(0)
        else:
            time.sleep(random.uniform(0.0001, 0.0012))

    def _target_exists_on_disk() -> bool:
        check_path = Path(abs_str) if dir_fd is None else (path_from_dir_fd(dir_fd) / raw)
        try:
            os.lstat(check_path)
            return True
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True

    def _can_continue(attempt_idx: int) -> bool:
        if not can_retry_replace or attempt_idx + 1 >= max_attempts:
            return False
        if attempt_idx + 1 < base_attempts:
            return True
        return _target_exists_on_disk()

    try:
        for attempt in range(max_attempts):
            try:
                leaf_handle, info_status = _nt_open_handle(
                    leaf_name,
                    root_handle=parent_handle,
                    desired_access=desired_access,
                    share_access=share_access,
                    create_disposition=create_disposition,
                    create_options=create_options,
                )
            except OSError as exc:
                if _can_continue(attempt) and getattr(exc, "winerror", None) in (
                    _ERROR_DELETE_PENDING,
                    _ERROR_ACCESS_DENIED,
                ):
                    _retry_pause(attempt)
                    continue
                raise

            created = info_status == 2  # FILE_CREATED
            retry_replace = False
            try:
                tag = _handle_tag_info(leaf_handle)
                if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                    raise UnsafePathError(f"Reparse point rejected: {raw!r}")
                if tag.FileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
                    raise IsADirectoryError(f"Path is a directory: {raw!r}")
                std = _handle_standard_info(leaf_handle)
                if std.Directory:
                    raise IsADirectoryError(f"Path is a directory: {raw!r}")
                if not allow_existing_hardlinks and std.NumberOfLinks > 1:
                    raise UnsafePathError(
                        f"Hardlinked file rejected (nNumberOfLinks={std.NumberOfLinks})"
                    )
                if std.NumberOfLinks == 0 or std.DeletePending:
                    if _can_continue(attempt):
                        retry_replace = True
                    else:
                        raise FileNotFoundError(
                            errno.ENOENT,
                            "File is unlinked or delete-pending",
                            raw,
                        )
                if not retry_replace:
                    try:
                        _assert_canonical_match(leaf_handle, expected_drive, expected_parts)
                    except (OSError, UnsafePathError) as exc:
                        winerr = getattr(exc, "winerror", None)
                        unlinked_now = winerr in (
                            _ERROR_DELETE_PENDING,
                            _ERROR_FILE_NOT_FOUND,
                            _ERROR_PATH_NOT_FOUND,
                            _ERROR_ACCESS_DENIED,
                        )
                        if not unlinked_now and isinstance(exc, UnsafePathError):
                            try:
                                std_after = _handle_standard_info(leaf_handle)
                                unlinked_now = bool(
                                    std_after.NumberOfLinks == 0 or std_after.DeletePending
                                )
                            except OSError as std_exc:
                                unlinked_now = getattr(std_exc, "winerror", None) in (
                                    _ERROR_DELETE_PENDING,
                                    _ERROR_FILE_NOT_FOUND,
                                    _ERROR_PATH_NOT_FOUND,
                                    _ERROR_ACCESS_DENIED,
                                )
                        if can_retry_replace and unlinked_now:
                            if _can_continue(attempt):
                                retry_replace = True
                            else:
                                raise FileNotFoundError(
                                    errno.ENOENT,
                                    "File was unlinked during concurrent replacement",
                                    raw,
                                ) from exc
                        else:
                            raise
                if not retry_replace:
                    if trunc_flag and not created:
                        eof = _FILE_END_OF_FILE_INFO_STRUCT(EndOfFile=0)
                        if not _kernel32.SetFileInformationByHandle(
                            leaf_handle,
                            _FILE_END_OF_FILE_INFO,
                            ctypes.byref(eof),
                            ctypes.sizeof(eof),
                        ):
                            raise ctypes.WinError(ctypes.get_last_error())
                    return msvcrt.open_osfhandle(leaf_handle.value, os_flags | os.O_BINARY)
            except BaseException:
                if created:
                    disp = _FILE_DISPOSITION_INFO_STRUCT(DeleteFile=True)
                    _kernel32.SetFileInformationByHandle(
                        leaf_handle,
                        _FILE_DISPOSITION_INFO,
                        ctypes.byref(disp),
                        ctypes.sizeof(disp),
                    )
                _kernel32.CloseHandle(leaf_handle)
                raise
            # Unlinked/delete-pending generation during concurrent atomic_replace: close and retry.
            _kernel32.CloseHandle(leaf_handle)
            _retry_pause(attempt)
    finally:
        if owns_parent:
            _kernel32.CloseHandle(parent_handle)

    raise FileNotFoundError(errno.ENOENT, "File was unlinked during concurrent replacement", raw)


def open_dir_nofollow(path: Path | str, *, dir_fd: int | None = None) -> int:
    """Open a directory without following symlinks, junctions, or aliases."""
    if not IS_WINDOWS:
        return os.open(
            path,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )

    raw = os.fspath(path)
    if dir_fd is not None:
        if raw == ".":
            root_handle = wintypes.HANDLE(msvcrt.get_osfhandle(dir_fd))
            tag = _handle_tag_info(root_handle)
            if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise UnsafePathError("dir_fd refers to a reparse point")
            final = _handle_final_path(root_handle)
            drive, parts = _split_dos_path(final)
            joined_parts = "\\".join(parts)
            handle, _, _ = _walk_dir_handles(f"{drive}\\{joined_parts}", include_leaf=True)
            return msvcrt.open_osfhandle(handle.value, os.O_RDONLY)
        validate_windows_path(raw, relative=True)
        handle, owns, _, _, _ = _walk_rel_parent(dir_fd, raw, include_leaf=True)
        if not owns:
            # Should not happen since include_leaf=True with non-empty rel path
            raise UnsafePathError("Invalid directory open")
        return msvcrt.open_osfhandle(handle.value, os.O_RDONLY)

    validate_windows_path(raw, relative=False)
    abs_str = os.path.abspath(raw)
    handle, _, _ = _walk_dir_handles(abs_str, include_leaf=True)
    return msvcrt.open_osfhandle(handle.value, os.O_RDONLY)


def file_identity(fd_or_stat: int | os.stat_result) -> tuple[Any, ...]:
    """Return strong file identity (128-bit NTFS FileIdInfo on Windows; (st_dev, st_ino) on POSIX)."""
    if not IS_WINDOWS:
        st = os.fstat(fd_or_stat) if isinstance(fd_or_stat, int) else fd_or_stat
        return (st.st_dev, st.st_ino)
    if isinstance(fd_or_stat, int):
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd_or_stat))
        fid = _FILE_ID_INFO_STRUCT()
        if not _kernel32.GetFileInformationByHandleEx(
            handle, _FILE_ID_INFO, ctypes.byref(fid), ctypes.sizeof(fid)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return (int(fid.VolumeSerialNumber), bytes(fid.FileId))
    return (fd_or_stat.st_dev, fd_or_stat.st_ino)


def path_from_dir_fd(dir_fd: int) -> Path:
    """Resolve the canonical Path for an open directory descriptor."""
    if not IS_WINDOWS:
        raise NotImplementedError("path_from_dir_fd is only needed on Windows")
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(dir_fd))
    tag = _handle_tag_info(handle)
    if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise UnsafePathError("Directory handle refers to a reparse point")
    return Path(_handle_final_path(handle))


def _resolve_target(path: Path | str, dir_fd: int | None) -> Path:
    raw = os.fspath(path)
    p = Path(raw)
    if dir_fd is None:
        if IS_WINDOWS:
            validate_windows_path(raw, relative=False)
        return p
    if not IS_WINDOWS:
        return p
    validate_windows_path(raw, relative=True)
    return path_from_dir_fd(dir_fd) / p


def fsync_dir(path_or_fd: Path | str | int) -> None:
    """Flush directory metadata on POSIX; intentional no-op on Windows."""
    if IS_WINDOWS:
        return
    if isinstance(path_or_fd, int):
        try:
            os.fsync(path_or_fd)
        except OSError:
            pass
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(path_or_fd, flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_replace(
    src: Path | str,
    dst: Path | str,
    *,
    src_dir_fd: int | None = None,
    dst_dir_fd: int | None = None,
) -> None:
    """Atomically replace dst with src, rejecting reparse points and handling transient Windows sharing."""
    if not IS_WINDOWS:
        os.replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if dst_dir_fd is not None:
            fsync_dir(dst_dir_fd)
        else:
            fsync_dir(Path(dst).parent)
        return

    src_path = _resolve_target(src, src_dir_fd)
    dst_path = _resolve_target(dst, dst_dir_fd)
    if has_reparse_point_ancestor(src_path) or has_reparse_point_ancestor(dst_path):
        raise UnsafePathError("Refusing atomic replace involving a reparse point")

    if os.replace is not _ORIGINAL_OS_REPLACE:
        os.replace(src_path, dst_path)
        return

    delays = (0.005, 0.01, 0.02)
    for attempt in range(len(delays) + 1):
        try:
            if not _posix_rename_win32(src_path, dst_path):
                os.replace(src_path, dst_path)
            return
        except PermissionError:
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def scandir_dir(dir_fd: int):
    """Return an os.scandir iterator for an open directory descriptor."""
    if not IS_WINDOWS:
        return os.scandir(dir_fd)
    return os.scandir(path_from_dir_fd(dir_fd))


def stat_nofollow(path: Path | str, *, dir_fd: int | None = None) -> os.stat_result:
    """lstat a path (or relative child under dir_fd), rejecting Windows reparse points."""
    if not IS_WINDOWS:
        return os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    target = _resolve_target(path, dir_fd)
    if has_reparse_point_ancestor(target):
        raise UnsafePathError(f"Reparse point rejected: {target}")
    return os.lstat(target)


def mkdir_nofollow(path: Path | str, mode: int = 0o700, *, dir_fd: int | None = None) -> None:
    """Create a directory under optional dir_fd without traversing reparse points."""
    if not IS_WINDOWS:
        os.mkdir(path, mode, dir_fd=dir_fd)
        return
    target = _resolve_target(path, dir_fd)
    if has_reparse_point_ancestor(target.parent) or is_reparse_point(target):
        raise UnsafePathError(f"Reparse point rejected in parent: {target.parent}")
    validate_windows_component(target.name)
    os.mkdir(target, mode)


def unlink_nofollow(path: Path | str, *, dir_fd: int | None = None) -> None:
    """Unlink a file under optional dir_fd without following reparse points."""
    if not IS_WINDOWS:
        os.unlink(path, dir_fd=dir_fd)
        return
    target = _resolve_target(path, dir_fd)
    if has_reparse_point_ancestor(target):
        raise UnsafePathError(f"Reparse point rejected on unlink: {target}")
    os.unlink(target)


def rmdir_nofollow(path: Path | str, *, dir_fd: int | None = None) -> None:
    """Remove an empty directory under optional dir_fd."""
    if not IS_WINDOWS:
        os.rmdir(path, dir_fd=dir_fd)
        return
    target = _resolve_target(path, dir_fd)
    if has_reparse_point_ancestor(target):
        raise UnsafePathError(f"Reparse point rejected on rmdir: {target}")
    os.rmdir(target)


def pread_fd(fd: int, size: int, offset: int) -> bytes:
    """Read up to size bytes at offset from fd."""
    if not IS_WINDOWS:
        return os.pread(fd, size, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def pwrite_fd(fd: int, data: bytes, offset: int) -> int:
    """Write data at offset to fd."""
    if not IS_WINDOWS:
        return os.pwrite(fd, data, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.write(fd, data)


def available_disk_bytes(path_or_dir_fd: Path | str | int) -> int:
    """Return free bytes available to the current user on the volume."""
    if not IS_WINDOWS:
        if isinstance(path_or_dir_fd, int):
            st = os.fstatvfs(path_or_dir_fd)
        else:
            st = os.statvfs(path_or_dir_fd)
        return int(st.f_bavail * st.f_frsize)
    target = (
        path_from_dir_fd(path_or_dir_fd)
        if isinstance(path_or_dir_fd, int)
        else Path(path_or_dir_fd)
    )
    free_avail = ctypes.c_uint64(0)
    total = ctypes.c_uint64(0)
    total_free = ctypes.c_uint64(0)
    if _kernel32.GetDiskFreeSpaceExW(
        str(target), ctypes.byref(free_avail), ctypes.byref(total), ctypes.byref(total_free)
    ):
        return int(free_avail.value)
    return int(shutil.disk_usage(target).free)

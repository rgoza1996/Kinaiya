"""Cross-platform advisory/mandatory file locking (flock on POSIX, LockFileEx on Windows)."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from core.platform.fs import open_dir_nofollow, open_nofollow
from core.platform.security import (
    SecurityBoundaryError,
    ensure_owner_dir,
    harden_owner_only,
    is_upgradeable_owner_fd,
    verify_owner_only,
)

IS_WINDOWS = sys.platform == "win32"


class LockUnavailable(BlockingIOError):
    """Raised when a non-blocking lock cannot be acquired."""


if IS_WINDOWS:
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    _LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
    _ERROR_LOCK_VIOLATION = 33
    _ERROR_IO_PENDING = 997
    _ERROR_NOT_LOCKED = 158

    class _OVERLAPPED_OFFSET(ctypes.Structure):
        _fields_ = [
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
        ]

    class _OVERLAPPED_UNION(ctypes.Union):
        _fields_ = [
            ("s", _OVERLAPPED_OFFSET),
            ("Pointer", ctypes.c_void_p),
        ]

    class _OVERLAPPED(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("u", _OVERLAPPED_UNION),
            ("hEvent", wintypes.HANDLE),
        ]

    _kernel32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.LockFileEx.restype = wintypes.BOOL
    _kernel32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_OVERLAPPED),
    ]
    _kernel32.UnlockFileEx.restype = wintypes.BOOL


def lock_fd(fd: int, *, exclusive: bool = True, nonblocking: bool = True) -> None:
    """Acquire a shared or exclusive file lock on an open file descriptor."""
    if not IS_WINDOWS:
        import fcntl

        op = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if nonblocking:
            op |= fcntl.LOCK_NB
        try:
            fcntl.flock(fd, op)
        except BlockingIOError as exc:
            raise LockUnavailable(exc.errno, exc.strerror) from exc
        return

    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    flags = 0
    if exclusive:
        flags |= _LOCKFILE_EXCLUSIVE_LOCK
    if nonblocking:
        flags |= _LOCKFILE_FAIL_IMMEDIATELY
    overlapped = _OVERLAPPED()
    if not _kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
        err = ctypes.get_last_error()
        if err in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
            raise LockUnavailable(errno.EAGAIN, f"Lock unavailable (winerror={err})")
        raise ctypes.WinError(err)


def unlock_fd(fd: int) -> None:
    """Release a lock on an open file descriptor."""
    if not IS_WINDOWS:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)
        return

    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    overlapped = _OVERLAPPED()
    if not _kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped)):
        err = ctypes.get_last_error()
        if err != _ERROR_NOT_LOCKED:
            raise ctypes.WinError(err)


@contextmanager
def file_lock(
    path: Path | str,
    *,
    exclusive: bool = True,
    nonblocking: bool = True,
    mode: int = 0o600,
) -> Iterator[int]:
    """Open/create an owner-hardened lockfile (no-follow) and hold lock_fd across context."""
    target = Path(os.path.abspath(path))
    ensure_owner_dir(target.parent)
    created = False
    try:
        fd = open_nofollow(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, mode)
        created = True
    except FileExistsError:
        fd = open_nofollow(target, os.O_RDWR, mode)
    try:
        if created:
            harden_owner_only(fd, is_dir=False)
        else:
            try:
                verify_owner_only(fd, is_dir=False, label=str(target))
            except PermissionError:
                if not is_upgradeable_owner_fd(fd, is_dir=False):
                    raise SecurityBoundaryError(f"{target} has unsafe permissions") from None
                harden_owner_only(fd, is_dir=False)
                verify_owner_only(fd, is_dir=False, label=str(target))
        lock_fd(fd, exclusive=exclusive, nonblocking=nonblocking)
        try:
            yield fd
        finally:
            try:
                unlock_fd(fd)
            except OSError:
                pass
    finally:
        os.close(fd)


@contextmanager
def lock_dir_sidecar(
    dir_path: Path | str,
    *,
    exclusive: bool = True,
    nonblocking: bool = True,
    sidecar_name: str = ".kinaiya.dir.lock",
) -> Iterator[int]:
    """Lock a directory via flock(dir_fd) on POSIX or a sidecar .lock file on Windows."""
    target = Path(os.path.abspath(dir_path))
    if not IS_WINDOWS:
        dir_fd = open_dir_nofollow(target)
        try:
            lock_fd(dir_fd, exclusive=exclusive, nonblocking=nonblocking)
            try:
                yield dir_fd
            finally:
                try:
                    unlock_fd(dir_fd)
                except OSError:
                    pass
        finally:
            os.close(dir_fd)
        return

    with file_lock(target / sidecar_name, exclusive=exclusive, nonblocking=nonblocking) as fd:
        yield fd

"""Protected owner-only SQLite, directory lock, and private byte storage."""

from __future__ import annotations

import os
import sqlite3
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.platform.fs import (
    UnsafePathError,
    atomic_replace,
    file_identity,
    has_reparse_point_ancestor,
    is_reparse_point,
    open_nofollow,
    validate_windows_path,
)
from core.platform.locking import LockUnavailable, lock_dir_sidecar, lock_fd, unlock_fd
from core.platform.security import (
    SecurityBoundaryError,
    ensure_owner_dir,
    harden_owner_only,
    is_upgradeable_owner_fd,
    verify_owner_only,
)

IS_WINDOWS = sys.platform == "win32"
_SENTINEL = object()


def ensure_outside_workspace(
    path: Path | str,
    workspace: Path | str | None,
    *,
    label: str = "Storage",
) -> Path:
    """Validate path has no reparse aliases and sits outside workspace."""
    raw = os.fspath(path)
    if IS_WINDOWS:
        validate_windows_path(raw, relative=False)
    abs_path = Path(os.path.abspath(raw))
    if is_reparse_point(abs_path) or has_reparse_point_ancestor(abs_path.parent):
        raise UnsafePathError(f"{label} path cannot traverse symlinks or reparse points")
    if workspace is not None:
        ws_raw = os.fspath(workspace)
        if IS_WINDOWS:
            validate_windows_path(ws_raw, relative=False)
        ws_abs = Path(os.path.abspath(ws_raw))
        if is_reparse_point(ws_abs) or has_reparse_point_ancestor(ws_abs):
            raise UnsafePathError(f"{label} workspace cannot contain symlinks or reparse points")
        ws_resolved = ws_abs.resolve()
        if abs_path == ws_resolved or abs_path.is_relative_to(ws_resolved):
            raise ValueError(f"{label} must be protected outside the workspace")
        if abs_path.exists() and abs_path.resolve() != abs_path:
            raise UnsafePathError(f"{label} path resolved through an alias")
    return abs_path


def harden_sqlite_siblings(path: Path | str) -> None:
    """Ensure SQLite -wal, -shm, and -journal sibling files are owner-only."""
    base = Path(path)
    for suffix in ("-wal", "-shm", "-journal"):
        sibling = Path(f"{base}{suffix}")
        if os.path.lexists(sibling) and not is_reparse_point(sibling):
            try:
                harden_owner_only(sibling, is_dir=False)
            except OSError:
                pass


def open_protected_sqlite(
    path: Path | str | None,
    workspace: Path | str | None = None,
    *,
    report_created: bool = False,
    allow_existing_umask_upgrade: bool = False,
    readonly: bool = False,
    check_same_thread: bool = True,
    isolation_level: Any = _SENTINEL,
    factory: type[sqlite3.Connection] | None = None,
    timeout: float = 5.0,
) -> sqlite3.Connection | tuple[sqlite3.Connection, bool]:
    """Open or create an owner-only SQLite database outside the workspace."""
    connect_kwargs: dict[str, Any] = {
        "check_same_thread": check_same_thread,
        "timeout": timeout,
    }
    if isolation_level is not _SENTINEL:
        connect_kwargs["isolation_level"] = isolation_level
    if factory is not None:
        connect_kwargs["factory"] = factory

    if path is None:
        conn = sqlite3.connect(":memory:", **connect_kwargs)
        return (conn, True) if report_created else conn

    target = ensure_outside_workspace(path, workspace, label="SQLite storage")
    if readonly:
        if has_reparse_point_ancestor(target.parent) or not target.parent.is_dir():
            raise SecurityBoundaryError("SQLite storage parent directory is missing or unsafe")
        verify_owner_only(target.parent, is_dir=True, label=str(target.parent))
    else:
        ensure_owner_dir(target.parent, inherit_children=True)

    created = False
    if readonly:
        fd = open_nofollow(target, os.O_RDONLY, 0o600, share_for_replace=True)
    elif report_created:
        try:
            fd = open_nofollow(
                target, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, share_for_replace=True
            )
            created = True
        except FileExistsError:
            fd = open_nofollow(target, os.O_RDWR, 0o600, share_for_replace=True)
    else:
        try:
            fd = open_nofollow(
                target, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, share_for_replace=True
            )
            created = True
        except FileExistsError:
            fd = open_nofollow(target, os.O_RDWR, 0o600, share_for_replace=True)

    try:
        if created:
            harden_owner_only(fd, is_dir=False)
        elif allow_existing_umask_upgrade and not readonly:
            try:
                verify_owner_only(fd, is_dir=False, label=str(target))
            except PermissionError:
                if not is_upgradeable_owner_fd(fd, is_dir=False):
                    raise
                harden_owner_only(fd, is_dir=False)
        verify_owner_only(fd, is_dir=False, label=str(target))
        opened_id = file_identity(fd)

        if readonly and not IS_WINDOWS:
            db = sqlite3.connect(f"file:/proc/self/fd/{fd}?mode=ro", uri=True, **connect_kwargs)
        elif readonly:
            db = sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True, **connect_kwargs)
        else:
            db = sqlite3.connect(str(target), **connect_kwargs)

        try:
            check_fd = open_nofollow(target, os.O_RDONLY, 0o600, share_for_replace=True)
            try:
                if file_identity(check_fd) != opened_id:
                    raise SecurityBoundaryError("SQLite storage identity changed during open")
            finally:
                os.close(check_fd)
        except BaseException:
            db.close()
            raise

        if not readonly:
            harden_sqlite_siblings(target)
        return (db, created) if report_created else db
    finally:
        os.close(fd)


@contextmanager
def locked_storage_dir(
    path: Path | str,
    *,
    workspace: Path | str | None = None,
    timeout_s: float = 5.0,
    sidecar_name: str | None = None,
) -> Iterator[None]:
    """Serialize storage directory initialization via flock(dir_fd) or sidecar .lock."""
    target = ensure_outside_workspace(path, workspace, label="Storage")
    ensure_owner_dir(target.parent, inherit_children=True)
    name = sidecar_name or f".{target.name}.dir.lock"
    deadline = time.monotonic() + float(timeout_s)
    while True:
        lock_cm = lock_dir_sidecar(
            target.parent, exclusive=True, nonblocking=True, sidecar_name=name
        )
        try:
            lock_cm.__enter__()
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LockUnavailable(f"Storage startup lock timed out: {target}") from None
            time.sleep(0.01)
    try:
        yield
    finally:
        lock_cm.__exit__(None, None, None)


def atomic_write_private_bytes(
    path: Path | str,
    data: bytes,
    *,
    mode: int = 0o600,
    workspace: Path | str | None = None,
) -> None:
    """Atomically stage, harden, fsync, and replace a private file."""
    target = ensure_outside_workspace(path, workspace, label="Private file")
    ensure_owner_dir(target.parent, inherit_children=False)
    tmp_path = target.parent / f".{target.name}.tmp.{uuid.uuid4().hex}"
    fd = open_nofollow(
        tmp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        mode,
        share_for_replace=True,
    )
    closed = False
    try:
        harden_owner_only(fd, is_dir=False)
        view = memoryview(data)
        written = 0
        while written < len(data):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("Short write while staging private file")
            written += n
        os.fsync(fd)
        verify_owner_only(fd, is_dir=False, label=str(tmp_path))
        os.close(fd)
        closed = True
        atomic_replace(tmp_path, target)
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        tmp_path.unlink(missing_ok=True)
        raise


def read_private_bytes(
    path: Path | str,
    *,
    max_bytes: int,
    verify_acl: bool = True,
    workspace: Path | str | None = None,
) -> bytes:
    """Read bounded bytes from an owner-only regular file without following aliases."""
    target = ensure_outside_workspace(path, workspace, label="Private file")
    fd = open_nofollow(target, os.O_RDONLY, 0o600, share_for_replace=True)
    try:
        if verify_acl:
            verify_owner_only(fd, is_dir=False, label=str(target))
        st = os.fstat(fd)
        if st.st_size > max_bytes:
            raise ValueError(f"Private file {target.name!r} exceeds size bound ({max_bytes} bytes)")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"Private file {target.name!r} exceeds size bound ({max_bytes} bytes)"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def acquire_sqlite_owner_lock(path: Path | str) -> int:
    """Acquire an exclusive lifetime nonblocking lock for an owner SQLite store.

    On POSIX, locks the SQLite file descriptor directly (matching existing contracts).
    On Windows, verifies the SQLite file is owner-only and locks an owner-hardened
    sidecar ``.lock`` file so LockFileEx never collides with SQLite's VFS locking.
    """
    target = Path(os.path.abspath(path))
    if not IS_WINDOWS:
        fd = open_nofollow(target, os.O_RDWR, 0o600, share_for_replace=True)
        try:
            verify_owner_only(fd, is_dir=False, label=str(target))
            opened_id = file_identity(fd)
            check_fd = open_nofollow(target, os.O_RDONLY, 0o600, share_for_replace=True)
            try:
                if file_identity(check_fd) != opened_id:
                    raise SecurityBoundaryError(f"Storage identity changed: {target}")
            finally:
                os.close(check_fd)
            lock_fd(fd, exclusive=True, nonblocking=True)
            return fd
        except BaseException:
            os.close(fd)
            raise

    check_fd = open_nofollow(target, os.O_RDONLY, 0o600, share_for_replace=True)
    try:
        verify_owner_only(check_fd, is_dir=False, label=str(target))
    finally:
        os.close(check_fd)

    lock_path = target.with_name(target.name + ".lock")
    created = False
    try:
        fd = open_nofollow(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        fd = open_nofollow(lock_path, os.O_RDWR, 0o600)
    try:
        if created:
            harden_owner_only(fd, is_dir=False)
        verify_owner_only(fd, is_dir=False, label=str(lock_path))
        lock_fd(fd, exclusive=True, nonblocking=True)
        return fd
    except BaseException:
        os.close(fd)
        raise


def release_sqlite_owner_lock(fd: int | None) -> None:
    """Unlock and close a descriptor returned by :func:`acquire_sqlite_owner_lock`."""
    if fd is None:
        return
    try:
        unlock_fd(fd)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass

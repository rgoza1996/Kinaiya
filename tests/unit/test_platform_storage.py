"""Unit tests for core.platform.storage (protected SQLite, WAL/SHM ACLs, locks, private bytes)."""

from __future__ import annotations

import ctypes
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from core.platform.fs import UnsafePathError
from core.platform.locking import LockUnavailable
from core.platform.security import SecurityBoundaryError, current_user_sid, verify_owner_only
from core.platform.storage import (
    acquire_sqlite_owner_lock,
    atomic_write_private_bytes,
    ensure_outside_workspace,
    harden_sqlite_siblings,
    locked_storage_dir,
    open_protected_sqlite,
    read_private_bytes,
    release_sqlite_owner_lock,
)

IS_WINDOWS = sys.platform == "win32"


def _assert_windows_get_security_info_owner_only(path: Path) -> None:
    """Independently inspect DACL via advapi32.GetSecurityInfo on Windows."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    handle = kernel32.CreateFileW(str(path), 0x00020000, 0x00000007, None, 3, 0x00200000, None)
    assert handle != ctypes.c_void_p(-1).value and handle is not None
    sd = ctypes.c_void_p()
    try:
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        assert (
            advapi32.GetSecurityInfo(
                handle,
                1,
                0x5,
                ctypes.byref(owner),
                None,
                ctypes.byref(dacl),
                None,
                ctypes.byref(sd),
            )
            == 0
        )
        ctrl = wintypes.WORD(0)
        rev = wintypes.DWORD(0)
        assert advapi32.GetSecurityDescriptorControl(sd, ctypes.byref(ctrl), ctypes.byref(rev))
        assert (ctrl.value & 0x1004) == 0x1004  # SE_DACL_PRESENT | SE_DACL_PROTECTED
        assert dacl.value
        owner_len = advapi32.GetLengthSid(owner)
        assert ctypes.string_at(owner, owner_len) == current_user_sid()
    finally:
        if sd.value:
            kernel32.LocalFree(sd)
        kernel32.CloseHandle(handle)


def test_open_protected_sqlite_wal_and_shm_acls(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = tmp_path / "data" / "vault.sqlite"

    db, created = open_protected_sqlite(db_path, workspace, report_created=True)
    assert created is True
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        with db:
            db.execute("INSERT INTO kv VALUES ('alpha', 'secret-value')")
        harden_sqlite_siblings(db_path)

        verify_owner_only(db_path, is_dir=False, label="vault.sqlite")
        wal_path = Path(f"{db_path}-wal")
        shm_path = Path(f"{db_path}-shm")
        assert wal_path.exists()
        assert shm_path.exists()
        verify_owner_only(wal_path, is_dir=False, label="vault.sqlite-wal")
        verify_owner_only(shm_path, is_dir=False, label="vault.sqlite-shm")
        if IS_WINDOWS:
            _assert_windows_get_security_info_owner_only(db_path)
            _assert_windows_get_security_info_owner_only(wal_path)
            _assert_windows_get_security_info_owner_only(shm_path)
    finally:
        db.close()

    # Reopen existing and readonly.
    db2, created2 = open_protected_sqlite(db_path, workspace, report_created=True)
    assert created2 is False
    assert db2.execute("SELECT v FROM kv WHERE k='alpha'").fetchone() == ("secret-value",)
    db2.close()

    ro = open_protected_sqlite(db_path, workspace, readonly=True)
    try:
        assert ro.execute("SELECT v FROM kv WHERE k='alpha'").fetchone() == ("secret-value",)
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO kv VALUES ('beta', 'fail')")
    finally:
        ro.close()


def test_sqlite_owner_lock_does_not_collide_with_sqlite_queries(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = tmp_path / "data" / "locked.sqlite"
    db = open_protected_sqlite(db_path, workspace)
    lock_fd = acquire_sqlite_owner_lock(db_path)
    try:
        with db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO items VALUES (1)")
        assert db.execute("SELECT id FROM items").fetchall() == [(1,)]
        with pytest.raises(LockUnavailable):
            acquire_sqlite_owner_lock(db_path)
    finally:
        release_sqlite_owner_lock(lock_fd)
        db.close()

    # Lock is acquirable again after release.
    lock_fd2 = acquire_sqlite_owner_lock(db_path)
    release_sqlite_owner_lock(lock_fd2)


def test_workspace_containment_refusal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(ValueError, match="outside the workspace"):
        ensure_outside_workspace(workspace / "inside.sqlite", workspace)
    with pytest.raises(ValueError, match="outside the workspace"):
        open_protected_sqlite(workspace / "inside.sqlite", workspace)
    with pytest.raises(ValueError, match="outside the workspace"):
        atomic_write_private_bytes(workspace / "secret.bin", b"nope", workspace=workspace)
    with pytest.raises(ValueError, match="outside the workspace"):
        with locked_storage_dir(workspace / "state.sqlite", workspace=workspace):
            pass

    if IS_WINDOWS:
        real_outside = tmp_path / "outside"
        real_outside.mkdir()
        junction = tmp_path / "ws_junction"
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(real_outside)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, res.stderr
        with pytest.raises(UnsafePathError):
            open_protected_sqlite(junction / "db.sqlite", workspace)


def test_locked_storage_dir_serializes_and_times_out(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "data" / "state.sqlite"

    entered = threading.Event()
    release = threading.Event()
    holder_errors: list[BaseException] = []

    def hold_lock() -> None:
        try:
            with locked_storage_dir(target, workspace=workspace, timeout_s=2.0):
                entered.set()
                release.wait(timeout=5.0)
        except BaseException as exc:
            holder_errors.append(exc)

    t = threading.Thread(target=hold_lock, daemon=True)
    t.start()
    assert entered.wait(timeout=5.0)
    try:
        with pytest.raises(LockUnavailable):
            with locked_storage_dir(target, workspace=workspace, timeout_s=0.05):
                pass
    finally:
        release.set()
        t.join(timeout=5.0)
    assert not holder_errors

    # After holder exits, acquisition succeeds immediately.
    start = time.monotonic()
    with locked_storage_dir(target, workspace=workspace, timeout_s=1.0):
        pass
    assert time.monotonic() - start < 1.0


def test_atomic_write_and_read_private_bytes(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secret_file = tmp_path / "secrets" / "api.key"

    atomic_write_private_bytes(secret_file, b"sk-test-123456", workspace=workspace)
    verify_owner_only(secret_file, is_dir=False, label="api.key")
    assert read_private_bytes(secret_file, max_bytes=1024, workspace=workspace) == b"sk-test-123456"

    with pytest.raises(ValueError, match="exceeds size bound"):
        read_private_bytes(secret_file, max_bytes=4, workspace=workspace)

    if IS_WINDOWS:
        res = subprocess.run(
            ["icacls", str(secret_file), "/grant", "*S-1-5-32-545:(R)"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 0, res.stderr
        with pytest.raises(SecurityBoundaryError):
            read_private_bytes(secret_file, max_bytes=1024, verify_acl=True, workspace=workspace)

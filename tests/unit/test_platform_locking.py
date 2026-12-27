"""Unit tests for core.platform.locking (LockFileEx and sidecar directory locking)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.platform.fs import open_nofollow
from core.platform.locking import (
    LockUnavailable,
    file_lock,
    lock_dir_sidecar,
    lock_fd,
    unlock_fd,
)

IS_WINDOWS = sys.platform == "win32"


def _open_rw(path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT
    return open_nofollow(path, flags, 0o600)


def test_shared_shared_succeeds_and_shared_exclusive_blocks(tmp_path: Path) -> None:
    target = tmp_path / "shared.lock"
    fd1 = _open_rw(target)
    fd2 = _open_rw(target)
    try:
        lock_fd(fd1, exclusive=False, nonblocking=True)
        # Two independent descriptors can hold shared locks simultaneously.
        lock_fd(fd2, exclusive=False, nonblocking=True)

        fd3 = _open_rw(target)
        try:
            with pytest.raises(LockUnavailable):
                lock_fd(fd3, exclusive=True, nonblocking=True)
            # LockUnavailable must also satisfy BlockingIOError callers.
            with pytest.raises(BlockingIOError):
                lock_fd(fd3, exclusive=True, nonblocking=True)
        finally:
            os.close(fd3)
    finally:
        unlock_fd(fd2)
        unlock_fd(fd1)
        os.close(fd2)
        os.close(fd1)


def test_exclusive_blocks_both_shared_and_exclusive_until_unlock_or_close(tmp_path: Path) -> None:
    target = tmp_path / "excl.lock"
    fd1 = _open_rw(target)
    fd2 = _open_rw(target)
    try:
        lock_fd(fd1, exclusive=True, nonblocking=True)

        with pytest.raises(LockUnavailable):
            lock_fd(fd2, exclusive=True, nonblocking=True)
        with pytest.raises(LockUnavailable):
            lock_fd(fd2, exclusive=False, nonblocking=True)

        # Explicit unlock releases the exclusive lock.
        unlock_fd(fd1)
        lock_fd(fd2, exclusive=True, nonblocking=True)

        with pytest.raises(LockUnavailable):
            lock_fd(fd1, exclusive=True, nonblocking=True)
    finally:
        os.close(fd2)
        # Closing fd2 must release its lock so a new descriptor can acquire exclusive.
        fd3 = _open_rw(target)
        try:
            lock_fd(fd3, exclusive=True, nonblocking=True)
            unlock_fd(fd3)
        finally:
            os.close(fd3)
            os.close(fd1)


def test_file_lock_context_releases_on_exit_and_enforces_cross_process(tmp_path: Path) -> None:
    target = tmp_path / "ctx.lock"
    with file_lock(target, exclusive=True, nonblocking=True):
        # Cross-process contention check proves real OS LockFileEx/flock, not in-process state.
        probe_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from core.platform.locking import LockUnavailable, file_lock\n"
            "try:\n"
            "    with file_lock(Path(sys.argv[1]), exclusive=True, nonblocking=True):\n"
            "        sys.exit(0)\n"
            "except LockUnavailable:\n"
            "    sys.exit(42)\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", probe_code, str(target)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert res.returncode == 42

    # Once context exits, exclusive lock is available again.
    with file_lock(target, exclusive=True, nonblocking=True):
        pass


def test_lock_dir_sidecar_shared_and_exclusive(tmp_path: Path) -> None:
    lock_dir = tmp_path / "store_dir"
    lock_dir.mkdir()

    with lock_dir_sidecar(lock_dir, exclusive=False, nonblocking=True):
        with lock_dir_sidecar(lock_dir, exclusive=False, nonblocking=True):
            with pytest.raises(LockUnavailable):
                with lock_dir_sidecar(lock_dir, exclusive=True, nonblocking=True):
                    pass

    with lock_dir_sidecar(lock_dir, exclusive=True, nonblocking=True):
        if IS_WINDOWS:
            assert (lock_dir / ".kinaiya.dir.lock").is_file()
        with pytest.raises(LockUnavailable):
            with lock_dir_sidecar(lock_dir, exclusive=True, nonblocking=True):
                pass
        with pytest.raises(LockUnavailable):
            with lock_dir_sidecar(lock_dir, exclusive=False, nonblocking=True):
                pass

    # Released after context exit.
    with lock_dir_sidecar(lock_dir, exclusive=True, nonblocking=True):
        pass

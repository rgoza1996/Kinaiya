"""Unit tests for core.platform.process (is_pid_alive, SupervisorJob, CTRL_BREAK_EVENT)."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from core.platform.process import (
    SupervisorJob,
    capture_process_identity,
    is_pid_alive,
    popen_creation_flags,
    send_ctrl_break_or_sigint,
    terminate_process_tree,
)

IS_WINDOWS = sys.platform == "win32"


def test_is_pid_alive_live_exited_and_creation_time_mismatch() -> None:
    assert is_pid_alive(0) is False
    assert is_pid_alive(-42) is False

    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        creationflags=popen_creation_flags(new_group=True),
    )
    try:
        ident = capture_process_identity(proc.pid)
        assert ident is not None
        assert ident.pid == proc.pid
        assert is_pid_alive(proc.pid) is True
        assert is_pid_alive(proc.pid, expected_creation_time=ident.creation_time_100ns) is True
        if ident.creation_time_100ns is not None:
            assert (
                is_pid_alive(proc.pid, expected_creation_time=ident.creation_time_100ns + 1)
                is False
            )
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    assert is_pid_alive(proc.pid) is False
    assert capture_process_identity(proc.pid) is None


def test_supervisor_job_kills_grandchild_tree_on_close() -> None:
    if not IS_WINDOWS:
        pytest.skip("SupervisorJob kernel Job Object cleanup is Windows-specific")

    parent_script = (
        "import subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(gc.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    job = SupervisorJob(kill_on_close=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", parent_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=popen_creation_flags(new_group=True),
    )
    grandchild_pid: int | None = None
    try:
        job.assign(proc)
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line.isdigit(), f"Unexpected child stdout: {line!r}"
        grandchild_pid = int(line)

        assert is_pid_alive(proc.pid) is True
        assert is_pid_alive(grandchild_pid) is True

        # Closing the Job Object must kill both the child and its grandchild tree.
        job.close()
        proc.wait(timeout=10)

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not is_pid_alive(proc.pid) and not is_pid_alive(grandchild_pid):
                break
            time.sleep(0.05)

        assert is_pid_alive(proc.pid) is False
        assert is_pid_alive(grandchild_pid) is False
    finally:
        job.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_send_ctrl_break_or_sigint_on_new_process_group() -> None:
    if IS_WINDOWS:
        child_script = (
            "import signal, sys, time\n"
            "got = []\n"
            "signal.signal(signal.SIGBREAK, lambda s, f: got.append(s))\n"
            "print('READY', flush=True)\n"
            "deadline = time.monotonic() + 10.0\n"
            "while not got and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "print('GOT_BREAK' if got else 'TIMEOUT', flush=True)\n"
            "sys.exit(0 if got else 1)\n"
        )
    else:
        child_script = (
            "import signal, sys, time\n"
            "got = []\n"
            "signal.signal(signal.SIGINT, lambda s, f: got.append(s))\n"
            "print('READY', flush=True)\n"
            "deadline = time.monotonic() + 10.0\n"
            "while not got and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "print('GOT_BREAK' if got else 'TIMEOUT', flush=True)\n"
            "sys.exit(0 if got else 1)\n"
        )

    flags = popen_creation_flags(new_group=True)
    if IS_WINDOWS:
        assert flags == subprocess.CREATE_NEW_PROCESS_GROUP

    proc = subprocess.Popen(
        [sys.executable, "-c", child_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=flags,
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "READY"
        send_ctrl_break_or_sigint(proc)
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, f"stdout={out!r} stderr={err!r}"
        assert "GOT_BREAK" in out
    finally:
        if proc.poll() is None:
            terminate_process_tree(proc)

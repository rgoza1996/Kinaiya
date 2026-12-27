"""Gate 2 Challenger Phase 1 regression tests for Windows NTFS/ACL/Sandbox/Distribution."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from core.platform import win32_sandbox
from core.platform.fs import (
    UnsafePathError,
    atomic_replace,
    mkdir_nofollow,
    open_nofollow,
    stat_nofollow,
    unlink_nofollow,
)
from services.distribution.installation import (
    InstallError,
    Layout,
    active_generation_dir,
    launcher_text,
)

IS_WINDOWS = sys.platform == "win32"

pytestmark = [
    pytest.mark.skipif(not IS_WINDOWS, reason="Windows 11 Phase 1 challenger regression tests"),
    pytest.mark.win32_sandbox,
]


def _mklink_junction(link: Path, target: Path) -> None:
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, f"mklink /J failed: {res.stdout} {res.stderr}"


def test_atomic_replace_rejects_trailing_dot_space_when_dir_fd_none(tmp_path: Path) -> None:
    src = tmp_path / "src.txt"
    src.write_text("new", encoding="utf-8")
    target = tmp_path / "TrAiLiNg"
    target.write_text("orig", encoding="utf-8")

    with pytest.raises(UnsafePathError):
        atomic_replace(src, tmp_path / "TrAiLiNg. ")
    assert target.read_text(encoding="utf-8") == "orig"


def test_nofollow_helpers_reject_deep_junction_chain(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    deep_leaf = outside / "deep" / "leaf"
    deep_leaf.mkdir(parents=True)
    secret = deep_leaf / "secret.txt"
    secret.write_text("secret", encoding="utf-8")

    ws = tmp_path / "ws"
    (ws / "a").mkdir(parents=True)
    _mklink_junction(ws / "a" / "j1", outside)

    chain_file = ws / "a" / "j1" / "deep" / "leaf" / "secret.txt"
    with pytest.raises(UnsafePathError):
        stat_nofollow(chain_file)
    with pytest.raises(UnsafePathError):
        mkdir_nofollow(ws / "a" / "j1" / "deep" / "newdir")
    with pytest.raises(UnsafePathError):
        unlink_nofollow(chain_file)

    staged = ws / "staged.txt"
    staged.write_text("overwrite", encoding="utf-8")
    with pytest.raises(UnsafePathError):
        atomic_replace(staged, chain_file)

    assert secret.read_text(encoding="utf-8") == "secret"
    assert not (outside / "deep" / "newdir").exists()


def test_open_nofollow_survives_concurrent_multi_reader_atomic_replace(tmp_path: Path) -> None:
    live = tmp_path / "live.json"
    live.write_bytes(b'{"n":0}')
    errors: list[BaseException] = []
    stop = threading.Event()
    reads = [0, 0, 0, 0]

    def reader(idx: int) -> None:
        try:
            while not stop.is_set():
                fd = open_nofollow(live, os.O_RDONLY, share_for_replace=True)
                try:
                    data = os.read(fd, 4096)
                    assert data.startswith(b'{"n":') and data.endswith(b"}")
                    reads[idx] += 1
                finally:
                    os.close(fd)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(4)]
    for t in threads:
        t.start()
    try:
        for seq in range(1, 201):
            staged = tmp_path / f".tmp.{seq}"
            fd = open_nofollow(
                staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, share_for_replace=True
            )
            try:
                os.write(fd, f'{{"n":{seq}}}'.encode("ascii"))
            finally:
                os.close(fd)
            atomic_replace(staged, live)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=10)

    assert not errors, f"Concurrent multi-reader atomic_replace errors: {errors!r}"
    assert sum(reads) > 0


def test_concurrent_workspace_rw_readonly_roots_preserves_deny_aces_on_cleanup(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ro_root = ws / "ro_root"
    ro_root.mkdir()
    victim = ro_root / "victim.txt"
    victim.write_text("ORIGINAL", encoding="utf-8")

    py_exe = win32_sandbox.find_system_python(exclude_root=ws)
    assert py_exe is not None

    b_ready = ws / "b_ready.txt"
    a_done = ws / "a_done.txt"
    script_b = (
        "import pathlib, sys, time\n"
        f"ready = pathlib.Path({str(b_ready)!r})\n"
        f"a_done = pathlib.Path({str(a_done)!r})\n"
        f"victim = pathlib.Path({str(victim)!r})\n"
        "ready.write_text('ready')\n"
        "for _ in range(100):\n"
        "    if a_done.exists():\n"
        "        break\n"
        "    time.sleep(0.05)\n"
        "try:\n"
        "    victim.write_text('BREACHED')\n"
        "    print('BREACH')\n"
        "    sys.exit(2)\n"
        "except PermissionError:\n"
        "    print('DENIED')\n"
        "    sys.exit(0)\n"
    )

    p_a = win32_sandbox.spawn_workspace_sandbox(
        [py_exe, "-c", "print('A')"],
        workspace=ws,
        cwd=ws,
        deny_write=False,
        network=False,
        readonly_roots=(ro_root,),
        extra_ro_dirs=(Path(py_exe).parent, Path(sys.base_prefix)),
        merge_stderr_to_stdout=True,
    )
    p_b = win32_sandbox.spawn_workspace_sandbox(
        [py_exe, "-c", script_b],
        workspace=ws,
        cwd=ws,
        deny_write=False,
        network=False,
        readonly_roots=(ro_root,),
        extra_ro_dirs=(Path(py_exe).parent, Path(sys.base_prefix)),
        merge_stderr_to_stdout=True,
    )
    try:
        for _ in range(100):
            if b_ready.exists():
                break
            time.sleep(0.05)
        assert b_ready.exists()

        win32_sandbox.read_pipes_bounded(p_a, limit_bytes=65536, timeout_s=10.0)
        p_a.cleanup()

        h_ro = win32_sandbox._open_acl_handle(ro_root, is_dir=True, write_dac=False)
        assert h_ro is not None
        try:
            prot_ro, aces_ro = win32_sandbox._read_dacl_aces(h_ro)
        finally:
            win32_sandbox._kernel32.CloseHandle(h_ro)
        assert prot_ro is True
        assert any(
            a[0] == win32_sandbox._ACCESS_DENIED_ACE_TYPE and a[3] == p_b.ephemeral_sid
            for a in aces_ro
        ), "Cleaning up concurrent invocation A dropped invocation B's DENY ACE"
        assert win32_sandbox._derive_profile_sid(p_b.profile_name) is not None

        a_done.write_text("done")
        out_b, _ = win32_sandbox.read_pipes_bounded(p_b, limit_bytes=65536, timeout_s=10.0)
        assert p_b.returncode == 0, out_b.decode("utf-8", "replace")
        assert "DENIED" in out_b.decode("utf-8", "replace")
        assert victim.read_text(encoding="utf-8") == "ORIGINAL"
    finally:
        p_a.cleanup()
        p_b.cleanup()


def test_concurrent_grant_sid_access_no_lost_update_race(tmp_path: Path) -> None:
    shared_ro = tmp_path / "shared_ro"
    shared_ro.mkdir()
    profile_names = [f"Kinaiya.ChallengerRace.{i}" for i in range(4)]
    sids = [win32_sandbox._ensure_profile(name, "challenger race") for name in profile_names]
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5)
            win32_sandbox._grant_sid_access(
                shared_ro,
                sids[idx],
                win32_sandbox._FILE_RX,
                is_dir=True,
                inherit=True,
                fail_if_unwritable=True,
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert not errors, f"_grant_sid_access raised under concurrency: {errors!r}"

        h = win32_sandbox._open_acl_handle(shared_ro, is_dir=True, write_dac=False)
        assert h is not None
        try:
            _, aces = win32_sandbox._read_dacl_aces(h)
        finally:
            win32_sandbox._kernel32.CloseHandle(h)
        present = [any(a[3] == sid for a in aces) for sid in sids]
        assert all(present), f"Concurrent _grant_sid_access lost SIDs: {present!r}"
    finally:
        for name in profile_names:
            win32_sandbox._delete_profile_quiet(name)


def test_active_generation_dir_rejects_junction_generations_parent(tmp_path: Path) -> None:
    gen_id = "0123456789abcdef0123456789abcdef"
    outside = tmp_path / "outside_gens"
    (outside / gen_id).mkdir(parents=True)

    inst = tmp_path / "inst"
    inst.mkdir()
    _mklink_junction(inst / "generations", outside)
    (inst / "current.json").write_text(
        json.dumps({"generation": gen_id, "schema_version": 1}), encoding="utf-8"
    )
    layout = Layout(
        install=inst,
        data=tmp_path / "data",
        config=tmp_path / "cfg" / "config.json",
        workspace=tmp_path / "ws",
        cache=tmp_path / "cache",
        bin=tmp_path / "bin",
    )
    with pytest.raises(InstallError):
        active_generation_dir(layout)


def test_kinaiya_cmd_preserves_percent_env_metacharacter(tmp_path: Path) -> None:
    home = tmp_path / "home"
    layout = Layout.for_home(home)
    gen_id = "abcdef0123456789abcdef0123456789"
    gen_dir = layout.install / "generations" / gen_id
    src_dir = gen_dir / "source"
    (src_dir / "services").mkdir(parents=True)
    (src_dir / "services" / "__init__.py").write_text("", encoding="utf-8")
    (src_dir / "services" / "launcher.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(gen_dir / "runtime")],
        check=True,
        capture_output=True,
        timeout=30,
    )
    (layout.install / "current.json").write_text(
        json.dumps({"generation": gen_id, "schema_version": 1}), encoding="utf-8"
    )
    (gen_dir / "receipt.json").write_text(json.dumps({"source": "source"}), encoding="utf-8")
    layout.bin.mkdir(parents=True)
    cmd_path = layout.bin / "kinaiya.cmd"
    cmd_path.write_text(launcher_text(layout), encoding="utf-8")

    res = subprocess.run(
        [str(cmd_path), "%PATH%"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    parsed_argv = json.loads(res.stdout.strip().splitlines()[-1])
    assert parsed_argv[-1] == "%PATH%"

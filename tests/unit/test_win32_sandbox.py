"""Unit tests for core.platform.win32_sandbox and pure sandbox runners."""

from __future__ import annotations

import ctypes
import importlib.util
import os
import shutil
import socket
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from core.extensions.errors import CandidateFailure
from core.extensions.sandbox import SandboxLimits, run_selector
from core.platform import win32_sandbox
from core.plugins.errors import PluginCandidateFailure
from core.plugins.sandbox import PluginLimits, run_plugin

IS_WINDOWS = sys.platform == "win32"

pytestmark = [
    pytest.mark.skipif(not IS_WINDOWS, reason="Windows 11 Win32 sandbox tests"),
    pytest.mark.win32_sandbox,
]


def _import_tools_module():
    try:
        from services.agent import tools

        return tools
    except ModuleNotFoundError as exc:
        if exc.name != "fastapi" or importlib.util.find_spec("fastapi") is not None:
            raise
        fa = types.ModuleType("fastapi")
        fa.Depends = fa.FastAPI = fa.HTTPException = fa.Query = fa.Request = fa.Header = object
        mw = types.ModuleType("fastapi.middleware")
        cors = types.ModuleType("fastapi.middleware.cors")
        cors.CORSMiddleware = object
        sys.modules.update(
            {"fastapi": fa, "fastapi.middleware": mw, "fastapi.middleware.cors": cors}
        )
        try:
            from services.agent import tools

            return tools
        finally:
            for k in ("fastapi.middleware.cors", "fastapi.middleware", "fastapi"):
                sys.modules.pop(k, None)


def test_preflight_probe_passes() -> None:
    res = win32_sandbox.run_preflight_probe()
    assert res["ok"] is True
    assert res["positive_noop"] == "ok"
    assert res["negative_canary_read"] == "denied"
    assert res["negative_socket"] == "denied"


def test_pure_runners_execute_and_enforce_limits_and_cancel(tmp_path: Path) -> None:
    selector_src = tmp_path / "selector.py"
    selector_src.write_text(
        "def select_context(payload):\n    return [str(x) for x in payload.get('items', [])]\n",
        encoding="utf-8",
    )
    ids = run_selector(selector_src, {"items": ["a", "b"]})
    assert ids == ["a", "b"]

    # Pure plugin runner succeeds for valid code.
    plug_ok = b"def run(args):\n    return {'sum': args['x'] + args['y']}\n"
    assert run_plugin(plug_ok, {"x": 2, "y": 5}) == {"sum": 7}

    # Output flood kills Job Object cleanly without hanging.
    flood_src = tmp_path / "flood.py"
    flood_src.write_text(
        "import os\n"
        "def select_context(payload):\n"
        "    os.write(3, b'X' * 131072)\n"
        "    return ['never']\n",
        encoding="utf-8",
    )
    with pytest.raises(CandidateFailure, match="exceeded"):
        run_selector(
            flood_src,
            {},
            limits=SandboxLimits(wall_timeout_s=5.0, output_bytes=4096),
        )

    # Wall timeout kills Job Object cleanly.
    timeout_src = tmp_path / "spin.py"
    timeout_src.write_text(
        "import time\ndef select_context(payload):\n    time.sleep(30)\n    return ['never']\n",
        encoding="utf-8",
    )
    start = time.monotonic()
    with pytest.raises(CandidateFailure, match="timeout"):
        run_selector(
            timeout_src,
            {},
            limits=SandboxLimits(wall_timeout_s=0.4),
        )
    assert time.monotonic() - start < 5.0

    # Cancel event stops plugin runner within bounded time.
    cancel = threading.Event()
    plug_sleep = b"import time\ndef run(args):\n    time.sleep(30)\n    return {}\n"

    def _trigger_cancel() -> None:
        time.sleep(0.15)
        cancel.set()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    c_start = time.monotonic()
    with pytest.raises(PluginCandidateFailure, match="cancelled"):
        run_plugin(
            plug_sleep,
            {},
            limits=PluginLimits(wall_timeout_s=10.0),
            cancel_event=cancel,
        )
    t.join(timeout=2.0)
    assert time.monotonic() - c_start < 4.0


def test_find_windows_shell_prefers_pwsh_and_falls_back_to_powershell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()

    # 1. Non-workspace pwsh.exe is preferred when present.
    pwsh_dir = tmp_path / "pwsh_bin"
    pwsh_dir.mkdir()
    fake_pwsh = pwsh_dir / "pwsh.exe"
    fake_pwsh.write_bytes(b"MZ")
    monkeypatch.setattr(shutil, "which", lambda name: str(fake_pwsh) if "pwsh" in name else None)
    assert Path(win32_sandbox.find_windows_shell(workspace=ws)) == fake_pwsh

    # 2. pwsh.exe inside workspace is ignored; fallback to System32 powershell.exe.
    ws_pwsh = ws / "pwsh.exe"
    ws_pwsh.write_bytes(b"MZ")
    monkeypatch.setattr(shutil, "which", lambda name: str(ws_pwsh) if "pwsh" in name else None)
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("ProgramW6432", raising=False)
    fallback = Path(win32_sandbox.find_windows_shell(workspace=ws))
    assert fallback.name.lower() == "powershell.exe"
    assert "system32" in str(fallback).lower()

    argv = win32_sandbox.encode_powershell_command("Write-Output 'hi'", shell_exe=str(fallback))
    assert argv[0] == str(fallback)
    assert "-NoProfile" in argv
    assert "-NonInteractive" in argv
    assert "-EncodedCommand" in argv


@pytest.mark.asyncio
async def test_run_program_pins_file_share_read_snapshot(tmp_path: Path) -> None:
    from core.policy import ToolPolicy

    tools = _import_tools_module()
    ws = tmp_path / "workspace"
    ws.mkdir()

    src_file = tmp_path / "prog.py"
    src_bytes = (
        b"import sys\n"
        b"from pathlib import Path\n"
        b"data = Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        b"print('INPUT=' + data.strip())\n"
    )
    src_file.write_bytes(src_bytes)
    in_file = tmp_path / "input.txt"
    in_bytes = b"hello-win32-snapshot"
    in_file.write_bytes(in_bytes)

    import hashlib

    src_sha = hashlib.sha256(src_bytes).hexdigest()
    in_sha = hashlib.sha256(in_bytes).hexdigest()

    # Direct FILE_SHARE_READ pinning refuses concurrent write or delete while handle is open.
    snap_path = tmp_path / "pinned_snap.py"
    src_fd = os.open(src_file, os.O_RDONLY)
    try:
        handle, pinned = win32_sandbox.pin_readonly_snapshot(
            src_fd, snap_path, src_sha, 1024 * 1024, executable=False
        )
        try:
            with pytest.raises(PermissionError):
                with open(pinned, "wb"):
                    pass
            with pytest.raises(PermissionError):
                pinned.unlink()
        finally:
            win32_sandbox._kernel32.CloseHandle(win32_sandbox.wintypes.HANDLE(handle))
            pinned.unlink(missing_ok=True)
    finally:
        os.close(src_fd)

    # Full run_program execution uses native python.exe + pinned snapshot.
    policy = ToolPolicy(ws, allow_shell=True, allow_write=True)
    p_fd = os.open(src_file, os.O_RDONLY)
    i_fd = os.open(in_file, os.O_RDONLY)
    try:
        obs, ev = await tools.run_program(
            policy,
            p_fd,
            "python3",
            ["/kinaiya-input"],
            15.0,
            1,
            input_fd=i_fd,
            source_sha256=src_sha,
            input_sha256=in_sha,
        )
        assert "INPUT=hello-win32-snapshot" in obs
        assert ev.exit_code == 0
    finally:
        os.close(p_fd)
        os.close(i_fd)


def test_network_false_and_network_true_loopback_and_exemption_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    py_exe = win32_sandbox.find_system_python(exclude_root=ws)
    assert py_exe is not None

    # Bind a real local socket on 127.0.0.1:8760 (or another port in 8760..8764) to prove kernel block.
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bound_port = None
    for port in range(8760, 8765):
        try:
            srv.bind(("127.0.0.1", port))
            srv.listen(1)
            bound_port = port
            break
        except OSError:
            continue
    try:
        target_port = bound_port or 8760
        probe_script = (
            "import socket, sys\n"
            f"for host, port in (('127.0.0.1', {target_port}), ('1.1.1.1', 80)):\n"
            "    try:\n"
            "        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "        s.settimeout(0.5)\n"
            "        s.connect((host, port))\n"
            "        s.close()\n"
            "        print('CONNECTED', host, port)\n"
            "        sys.exit(2)\n"
            "    except OSError as exc:\n"
            "        print('BLOCKED', host, port, type(exc).__name__)\n"
            "sys.exit(0)\n"
        )
        # 1. network=False blocks outbound & loopback.
        proc0 = win32_sandbox.spawn_workspace_sandbox(
            [py_exe, "-c", probe_script],
            workspace=ws,
            cwd=ws,
            deny_write=False,
            network=False,
            extra_ro_dirs=(Path(py_exe).parent, Path(sys.base_prefix)),
            merge_stderr_to_stdout=True,
        )
        try:
            out0, _ = win32_sandbox.read_pipes_bounded(proc0, limit_bytes=65536, timeout_s=10.0)
            assert proc0.returncode == 0, out0.decode("utf-8", "replace")
            txt0 = out0.decode("utf-8", "replace")
            assert f"BLOCKED 127.0.0.1 {target_port}" in txt0
            assert "BLOCKED 1.1.1.1 80" in txt0
        finally:
            proc0.cleanup()

        # 2. network=True STILL blocks loopback :8760-:8764.
        loopback_script = (
            "import socket, sys\n"
            f"try:\n"
            f"    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "    s.settimeout(0.5)\n"
            f"    s.connect(('127.0.0.1', {target_port}))\n"
            "    s.close()\n"
            "    print('LOOPBACK_CONNECTED')\n"
            "    sys.exit(2)\n"
            "except OSError:\n"
            "    print('LOOPBACK_BLOCKED')\n"
            "    sys.exit(0)\n"
        )
        proc1 = win32_sandbox.spawn_workspace_sandbox(
            [py_exe, "-c", loopback_script],
            workspace=ws,
            cwd=ws,
            deny_write=False,
            network=True,
            extra_ro_dirs=(Path(py_exe).parent, Path(sys.base_prefix)),
            merge_stderr_to_stdout=True,
        )
        try:
            out1, _ = win32_sandbox.read_pipes_bounded(proc1, limit_bytes=65536, timeout_s=10.0)
            assert proc1.returncode == 0, out1.decode("utf-8", "replace")
            assert "LOOPBACK_BLOCKED" in out1.decode("utf-8", "replace")
        finally:
            proc1.cleanup()
    finally:
        srv.close()

    # 3. verify_no_loopback_exemptions refuses externally exempted SIDs.
    fake_sid = win32_sandbox._sddl_to_sid_bytes("S-1-15-2-9999")
    sid_buf = ctypes.create_string_buffer(fake_sid, len(fake_sid))
    sa_arr = (win32_sandbox._SID_AND_ATTRIBUTES * 1)()
    sa_arr[0].Sid = ctypes.cast(sid_buf, ctypes.c_void_p)
    sa_arr[0].Attributes = 0

    def _mock_get_cfg(count_ptr, arr_ptr):
        ctypes.cast(count_ptr, ctypes.POINTER(win32_sandbox.wintypes.DWORD))[0] = 1
        ctypes.cast(arr_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.cast(
            sa_arr, ctypes.c_void_p
        ).value
        return 0

    monkeypatch.setattr(
        win32_sandbox._firewallapi, "NetworkIsolationGetAppContainerConfig", _mock_get_cfg
    )
    monkeypatch.setattr(win32_sandbox._kernel32, "HeapFree", lambda _h, _f, _p: True)
    with pytest.raises(win32_sandbox.SandboxPolicyError, match="loopback exemption"):
        win32_sandbox.verify_no_loopback_exemptions([fake_sid])


def test_readonly_roots_protected_roots_and_ephemeral_cleanup(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ro_dir = ws / "readonly_ref"
    ro_dir.mkdir()
    ro_file = ro_dir / "immutable.txt"
    ro_file.write_text("locked-content", encoding="utf-8")
    rw_file = ws / "editable.txt"
    rw_file.write_text("initial", encoding="utf-8")

    py_exe = win32_sandbox.find_system_python(exclude_root=ws)
    assert py_exe is not None

    # 1. Missing nested protected_root fails closed.
    with pytest.raises(win32_sandbox.SandboxPolicyError, match="missing or unsafe"):
        win32_sandbox.spawn_workspace_sandbox(
            [py_exe, "-c", "print('x')"],
            workspace=ws,
            cwd=ws,
            deny_write=False,
            network=False,
            protected_roots=(ws / "missing_protected",),
        )

    # 2. readonly_roots allows reading, refuses writing/deleting/renaming, and cleans up DACLs & profile.
    probe = (
        "import os, pathlib, sys\n"
        f"ro = pathlib.Path({str(ro_dir)!r})\n"
        f"ro_file = pathlib.Path({str(ro_file)!r})\n"
        f"rw_file = pathlib.Path({str(ws / 'created.txt')!r})\n"
        "assert ro_file.read_text() == 'locked-content'\n"
        "rw_file.write_text('ok')\n"
        "for op_name, fn in [\n"
        "    ('write_ro_file', lambda: ro_file.write_text('pwned')),\n"
        "    ('create_in_ro', lambda: (ro / 'new.txt').write_text('pwned')),\n"
        "    ('unlink_ro_file', lambda: ro_file.unlink()),\n"
        "    ('rename_ro_dir', lambda: ro.rename(ro.parent / 'renamed_ro')),\n"
        "]:\n"
        "    try:\n"
        "        fn()\n"
        "        print('BREACH', op_name)\n"
        "        sys.exit(2)\n"
        "    except PermissionError:\n"
        "        print('DENIED', op_name)\n"
        "sys.exit(0)\n"
    )
    proc = win32_sandbox.spawn_workspace_sandbox(
        [py_exe, "-c", probe],
        workspace=ws,
        cwd=ws,
        deny_write=False,
        network=False,
        readonly_roots=(ro_dir,),
        extra_ro_dirs=(Path(py_exe).parent, Path(sys.base_prefix)),
        merge_stderr_to_stdout=True,
    )
    ephemeral_name = proc.profile_name
    assert win32_sandbox._EPHEMERAL_RW_RE.fullmatch(ephemeral_name)
    try:
        out, _ = win32_sandbox.read_pipes_bounded(proc, limit_bytes=65536, timeout_s=15.0)
        assert proc.returncode == 0, out.decode("utf-8", "replace")
        txt = out.decode("utf-8", "replace")
        assert "DENIED write_ro_file" in txt
        assert "DENIED create_in_ro" in txt
        assert "DENIED unlink_ro_file" in txt
        assert "DENIED rename_ro_dir" in txt
        assert (ws / "created.txt").read_text() == "ok"
        assert ro_file.read_text() == "locked-content"
    finally:
        proc.cleanup()

    # Verify zero leaked ephemeral profiles and zero residual DENY ACEs on ro_dir.
    assert win32_sandbox.cleanup_orphaned_profiles(ws) == 0
    h = win32_sandbox._open_acl_handle(ro_dir, is_dir=True, write_dac=False)
    assert h is not None
    try:
        _, aces = win32_sandbox._read_dacl_aces(h)
        assert all(a[0] != win32_sandbox._ACCESS_DENIED_ACE_TYPE for a in aces)
    finally:
        win32_sandbox._kernel32.CloseHandle(h)

    # 3. Crashed/uncleaned ephemeral profile is swept by cleanup_orphaned_profiles.
    orphan_proc = win32_sandbox.spawn_workspace_sandbox(
        [py_exe, "-c", "print('orphan')"],
        workspace=ws,
        cwd=ws,
        deny_write=False,
        network=False,
        readonly_roots=(ro_dir,),
        extra_ro_dirs=(Path(py_exe).parent, Path(sys.base_prefix)),
    )
    orphan_name = orphan_proc.profile_name
    try:
        win32_sandbox.read_pipes_bounded(orphan_proc, limit_bytes=4096, timeout_s=10.0)
    finally:
        # Simulate crash leaving ephemeral profile + DENY ACEs behind.
        orphan_proc.ephemeral_profile = False
        orphan_proc.cleanup()
    try:
        assert win32_sandbox.cleanup_orphaned_profiles(ws) >= 1
        assert win32_sandbox.cleanup_orphaned_profiles(ws) == 0
    finally:
        win32_sandbox._delete_profile_quiet(orphan_name)

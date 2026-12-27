"""Windows 11 unit tests for Phase 2 resource custody, GPU telemetry, LPAC/pipes, and AF_UNIX."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

if sys.platform != "win32":
    pytest.skip("Windows-only Phase 2 resource tests", allow_module_level=True)

from core.platform.fs import is_reparse_point
from core.platform.process import capture_process_identity
from packages.contracts import media
from packages.providers import owned_unix_http, qwen3_ipc, whistle_ipc, whistle_isolation
from packages.resources import _win32_job, gpu
from packages.resources.media_cgroup import MediaCgroupError, MediaCgroupPool
from packages.resources.media_processes import MediaLaunchBinding, MediaWorkerPool
from packages.resources.processes import WorkerIdentity, WorkerManager, WorkerSpec
from services.resources.gguf_peer import NativeLease

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _media_limits() -> media.MediaLimits:
    return media.MediaLimits(
        v=1,
        source=media.MediaSourceLimits(
            file_bytes=8388608,
            file_duration_ms=21600000,
            upload_chunk_bytes=4194304,
            owner_spool_bytes=16777216,
            global_spool_bytes=33554432,
            unsealed_uploads_per_owner=2,
            operations_global=2,
            live_spool_bytes=536870912,
            live_buffer_target_ms=120000,
            sealed_unstarted_ms=1800000,
        ),
        decode=media.MediaDecodeLimits(
            segment_ms=60000,
            cpu_ms=120000,
            wall_ms=300000,
            address_space_bytes=805306368,
            cpu_affinity_count=1,
            children_per_operation=1,
            children_global=2,
            track_limit=8,
            frames_per_track_segment=3600,
            pixels_per_frame=16777216,
            max_edge=4096,
            frame_rate=media.MediaQ(num=60, den=1),
            probe_metadata_bytes=1048576,
            stderr_bytes=65536,
        ),
        wire=media.MediaWireLimits(
            control_bytes=65536,
            body_bytes=16777216,
            audio_packet_ms=1000,
            image_bytes=8388608,
            clip_bytes=16777216,
            clip_ms=10000,
            consumer_packets=8,
            consumer_bytes=16777216,
            total_pending_bytes=67108864,
            live_backlog_ms=2000,
        ),
    )


def _media_binding(index: int = 1) -> MediaLaunchBinding:
    source_id = f"{index + 100:032x}"
    return MediaLaunchBinding(
        operation_id=f"{index + 1000:032x}",
        child_instance=f"{index:032x}",
        source=media.MediaNativeRef(backend_id="a" * 32, receipt_id=source_id, sha256="b" * 64),
        source_id=source_id,
        consumer=media.MediaConsumerRef(consumer_id="c" * 32, generation=1),
        fence=media.MediaFence(
            session=media.MediaSession(session_id="session", thread_id="thread", epoch=1),
            source_revision=1,
            generation=1,
            lease_generation=1,
        ),
        binding_sha256=hashlib.sha256(f"win-phase2-{index}".encode()).hexdigest(),
    )


def _bind_win32_af_unix_listener(path: Path) -> int:
    ws2 = owned_unix_http._ws2
    data = owned_unix_http._WSADATA()
    assert ws2.WSAStartup(0x0202, ctypes.byref(data)) == 0
    sock = ws2.WSASocketW(1, 1, 0, None, 0, 1)
    assert sock != owned_unix_http._INVALID_SOCKET
    raw_path = os.fsencode(str(path))
    assert len(raw_path) < 108
    addr = owned_unix_http._SOCKADDR_UN(sun_family=1, sun_path=raw_path)
    rc = ws2.bind(sock, ctypes.byref(addr), ctypes.sizeof(addr))
    assert rc == 0, f"bind failed with WSA error {ws2.WSAGetLastError()}"
    assert ws2.listen(sock, 4) == 0
    return sock


def _accept_win32_af_unix(listener_sock: int) -> int:
    ws2 = owned_unix_http._ws2
    accepted = ws2.accept(listener_sock, None, None)
    assert accepted != owned_unix_http._INVALID_SOCKET
    return accepted


# ---------------------------------------------------------------------------
# 1. WorkerManager & MediaCgroupPool (CREATE_SUSPENDED + Nested Job Objects)
# ---------------------------------------------------------------------------


async def test_worker_manager_win32_custody_tree_and_pid_reuse_resistance(tmp_path: Path):
    marker = tmp_path / "worker_pid.json"
    grandchild_pid_file = tmp_path / "grandchild.pid"
    child_code = (
        "import json, os, pathlib, subprocess, sys, time\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "pathlib.Path(sys.argv[2]).write_text(str(gc.pid), encoding='ascii')\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps({'pid': os.getpid(), 'gc': gc.pid}))\n"
        "time.sleep(60)\n"
    )
    spec = WorkerSpec(
        id="win_custody_worker",
        argv=(sys.executable, "-B", "-c", child_code, str(marker), str(grandchild_pid_file)),
        cwd=tmp_path,
        startup_timeout_s=10.0,
        stop_timeout_s=2.0,
    )

    async def readiness(worker_spec: WorkerSpec, process: object) -> bool:
        return grandchild_pid_file.exists() and marker.exists()

    manager = WorkerManager([spec], readiness=readiness)
    try:
        res = await manager.start("win_custody_worker")
        assert res["ok"] is True
        ident = manager.owned_identity("win_custody_worker")
        assert isinstance(ident, WorkerIdentity)
        assert ident.pid == res["pid"]
        assert manager.is_current(ident) is True

        managed = manager._workers["win_custody_worker"]
        assert managed.win32_job_handle is not None
        assert managed.win32_process_handle is not None
        assert _win32_job.is_process_in_job(managed.win32_process_handle, managed.win32_job_handle)
        gc_pid = int(grandchild_pid_file.read_text(encoding="ascii").strip())
        assert gc_pid in _win32_job.query_job_pids(managed.win32_job_handle)

        # PID reuse resistance: mutated start time must not match or stop live worker.
        stale = WorkerIdentity(ident.worker_id, ident.pid, ident.start_time + 1)
        assert manager.is_current(stale) is False
        stale_stop = await manager.stop_if_current(stale)
        assert stale_stop["ok"] is False
        assert stale_stop["error"] == "unowned-identity"
        assert manager.is_current(ident) is True

        # Matching identity stops worker and nested grandchild via Job Object.
        real_stop = await manager.stop_if_current(ident)
        assert real_stop["ok"] is True
        assert manager.is_current(ident) is False
        gc_handle = _win32_job.open_process_handle(gc_pid)
        if gc_handle is not None:
            try:
                assert _win32_job.wait_process_handle(gc_handle, 2000) is not None
            finally:
                _win32_job.close_handle(gc_handle)
    finally:
        await manager.close()


async def test_media_cgroup_pool_win32_snapshot_freeze_thaw_and_retirement(tmp_path: Path):
    with pytest.raises(MediaCgroupError):
        MediaCgroupPool(tmp_path, capacity=0)
    with pytest.raises(MediaCgroupError):
        MediaCgroupPool(tmp_path, capacity=3)

    cg_root = tmp_path / "cgroups"
    cg_root.mkdir()
    pool = MediaCgroupPool(cg_root, capacity=2)
    spec = WorkerSpec(
        id="media-test",
        argv=(sys.executable, "-B", "-c", "pass"),
        cwd=tmp_path,
        startup_timeout_s=5.0,
        stop_timeout_s=1.0,
    )

    async def _retire_noop(binding, child):
        return True

    worker_pool = MediaWorkerPool(
        spec,
        _media_limits(),
        current=lambda b: True,
        retire_dependencies=_retire_noop,
    )
    heartbeat = tmp_path / "heartbeat.txt"
    launch = worker_pool.register(_media_binding(1))
    scope = pool.create(launch)
    h_proc = None
    try:
        empty_snap = scope.snapshot()
        assert empty_snap.instance_id == scope._operation.instance_id
        assert empty_snap.populated == 0
        assert empty_snap.frozen is False
        assert empty_snap.observed_boottime_ns > 0

        # Spawn suspended child + grandchild, enroll into scope's Nested Job Object.
        script = (
            "import pathlib, subprocess, sys, time\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "i = 0\n"
            "while True:\n"
            "    i += 1\n"
            "    p.write_text(str(i), encoding='ascii')\n"
            "    time.sleep(0.05)\n"
        )
        h_proc, h_thread, pid, _ = _win32_job.spawn_suspended_process(
            [sys.executable, "-B", "-c", script, str(heartbeat)],
            cwd=tmp_path,
            env={},
        )
        try:
            _win32_job.assign_process_to_job(scope._operation.job_handle, h_proc)
            _win32_job.resume_and_close_thread(h_thread)
        except Exception:
            _win32_job.close_handle(h_thread)
            _win32_job.terminate_process_handle(h_proc, 1)
            _win32_job.close_handle(h_proc)
            h_proc = None
            raise

        deadline = time.monotonic() + 5.0
        while not heartbeat.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert heartbeat.exists()

        live_snap = scope.snapshot()
        assert live_snap.populated == 1
        assert live_snap.frozen is False
        assert live_snap.usage_usec >= 0

        # Freeze suspends process execution cleanly.
        scope.request_freeze()
        frozen_snap = scope.snapshot()
        assert frozen_snap.frozen is True
        time.sleep(0.05)
        frozen_val_1 = heartbeat.read_text(encoding="ascii")
        time.sleep(0.25)
        frozen_val_2 = heartbeat.read_text(encoding="ascii")
        assert frozen_val_1 == frozen_val_2

        # Thaw resumes process execution cleanly.
        scope.request_thaw()
        thawed_snap = scope.snapshot()
        assert thawed_snap.frozen is False
        deadline = time.monotonic() + 3.0
        while heartbeat.read_text(encoding="ascii") == frozen_val_2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert heartbeat.read_text(encoding="ascii") != frozen_val_2

        # Settle launch before closing scope (as MediaWorkerPool.settle does).
        worker_pool.fence(launch)
        await worker_pool.settle(launch)
        scope.fence()
        scope.request_kill()
        retirement = scope.close_after_settle(launch)
        assert retirement.instance_id == scope._operation.instance_id
        assert retirement.boot_id == empty_snap.boot_id
        assert _win32_job.wait_process_handle(h_proc, 2000) is not None
    finally:
        if h_proc is not None:
            _win32_job.close_handle(h_proc)
        await worker_pool.close()
        pool.close()


# ---------------------------------------------------------------------------
# 2. GPU Telemetry (DXGI + PDH + bounded/malformed rejection)
# ---------------------------------------------------------------------------


def test_windows_gpu_telemetry_live_or_graceful_none():
    telemetry = gpu.read_windows_gpu_telemetry(pid=os.getpid())
    if telemetry is None:
        assert gpu.read_gpu_memory() is None
        return
    assert isinstance(telemetry, dict)
    assert isinstance(telemetry["luid"], str) and telemetry["luid"].startswith("0x")
    assert 0 <= telemetry["total_bytes"] <= gpu._MAX_COUNTER_BYTES
    assert 0 <= telemetry["used_bytes"] <= gpu._MAX_COUNTER_BYTES
    assert 0 <= telemetry["free_bytes"] <= gpu._MAX_COUNTER_BYTES
    mem = gpu.read_gpu_memory()
    assert mem is not None
    assert mem["total_bytes"] == telemetry["total_bytes"]


def test_windows_gpu_counter_bounds_and_malformed_rejection(monkeypatch):
    assert gpu._bound_bytes(0) == 0
    assert gpu._bound_bytes(gpu._MAX_COUNTER_BYTES) == gpu._MAX_COUNTER_BYTES
    for bad_val in (-1, gpu._MAX_COUNTER_BYTES + 1, "not-an-int", float("nan"), float("inf"), True):
        assert gpu._bound_bytes(bad_val) is None
    for bad_str in ("-1", str(gpu._MAX_COUNTER_BYTES + 1), "not-an-int", "nan", "inf", "12.5"):
        assert gpu._parse_counter(bad_str) is None

    fake_adapters = [
        {
            "luid": "0x00000000_0x00001001",
            "description": "Fake AMD Adapter",
            "vendor_id": 0x1002,
            "device_id": 0x744C,
            "dedicated_video_memory": 8 * 1024**3,
            "dxgi_budget_bytes": 7 * 1024**3,
            "dxgi_current_usage_bytes": 1024**3,
            "pci_bus_id": "0000:03:00.0",
        },
        {
            "luid": "0x00000000_0x00002002",
            "description": "Other Hardware Adapter",
            "vendor_id": 0x10DE,
            "device_id": 0x2684,
            "dedicated_video_memory": 8 * 1024**3,
            "dxgi_budget_bytes": 7 * 1024**3,
            "dxgi_current_usage_bytes": 0,
            "pci_bus_id": "0000:04:00.0",
        },
    ]
    monkeypatch.setattr(gpu, "_enumerate_dxgi_adapters", lambda: fake_adapters)
    monkeypatch.setattr(
        gpu,
        "_setupapi_display_bdfs",
        lambda: {"0000:03:00.0": (0x1002, 0x744C), "0000:04:00.0": (0x10DE, 0x2684)},
    )

    # Rejects oversized adapter counter (fail-closed None) & oversized process VRAM (> dedicated).
    monkeypatch.setattr(
        gpu,
        "_read_pdh_gpu_counters",
        lambda include_utilization=True: {
            "adapter_memory": {"0x00000000_0x00001001": gpu._MAX_COUNTER_BYTES + 4096},
            "process_memory": {(os.getpid(), "0x00000000_0x00001001"): 9 * 1024**3},
            "engine_utilization": {},
        },
    )
    assert gpu.read_amd_process_vram(os.getpid(), "0000:03:00.0") is None
    assert gpu.read_windows_gpu_telemetry("0000:03:00.0", pid=os.getpid()) is None

    # Valid adapter memory + oversized process memory -> bounded telemetry with process_vram_bytes=None.
    monkeypatch.setattr(
        gpu,
        "_read_pdh_gpu_counters",
        lambda include_utilization=True: {
            "adapter_memory": {"0x00000000_0x00001001": 1024 * 1024},
            "process_memory": {(os.getpid(), "0x00000000_0x00001001"): gpu._MAX_COUNTER_BYTES + 1},
            "engine_utilization": {},
        },
    )
    tele = gpu.read_windows_gpu_telemetry("0000:03:00.0", pid=os.getpid())
    assert tele is not None
    assert tele["used_bytes"] == 1024 * 1024
    assert tele["process_vram_bytes"] is None

    # Rejects when process also uses VRAM on a different hardware LUID.
    monkeypatch.setattr(
        gpu,
        "_read_pdh_gpu_counters",
        lambda include_utilization=True: {
            "adapter_memory": {"0x00000000_0x00001001": 1024 * 1024},
            "process_memory": {
                (os.getpid(), "0x00000000_0x00001001"): 4096,
                (os.getpid(), "0x00000000_0x00002002"): 4096,
            },
            "engine_utilization": {},
        },
    )
    assert gpu.read_amd_process_vram(os.getpid(), "0000:03:00.0") is None


# ---------------------------------------------------------------------------
# 3. Whistle/Qwen3 Isolation (LPAC network probe) + Named Pipes
# ---------------------------------------------------------------------------


async def test_whistle_isolation_requires_appcontainer_and_returns_lpac_inside_sandbox(
    tmp_path: Path,
):
    with pytest.raises(RuntimeError, match="AppContainer"):
        whistle_isolation.deny_network()

    out_file = tmp_path / "isolation.json"
    script = (
        "import json, pathlib, sys, time\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "from packages.providers import whistle_isolation\n"
        "pathlib.Path(sys.argv[1]).write_text("
        "json.dumps({'isolation': whistle_isolation.deny_network()}), encoding='utf-8')\n"
        "time.sleep(10)\n"
    )
    spec = WorkerSpec(
        id="whistle_lpac_probe",
        argv=(sys.executable, "-B", "-c", script, str(out_file)),
        cwd=tmp_path,
        startup_timeout_s=15.0,
        stop_timeout_s=1.0,
        sandbox_profile="Kinaiya.Whistle.IsolationTest",
        sandbox_ro_dirs=(_REPO_ROOT, Path(sys.executable).parent),
        sandbox_rw_dirs=(tmp_path,),
    )

    async def ready(worker_spec: WorkerSpec, process: object) -> bool:
        return out_file.exists()

    manager = WorkerManager([spec], readiness=ready)
    try:
        res = await manager.start("whistle_lpac_probe")
        assert res["ok"] is True, res
        payload = json.loads(out_file.read_text(encoding="utf-8"))
        assert payload["isolation"] == "lpac-network-v1"
    finally:
        await manager.close()


def test_qwen3_ipc_accepts_lpac_network_v1_and_rejects_unknown():
    inc = "b" * 64
    pid = os.getpid()
    hello = {
        "version": qwen3_ipc.VERSION,
        "kind": "hello",
        "pid": pid,
        "incarnation": inc,
        "profile": qwen3_ipc.PROFILE,
        "model": qwen3_ipc.MODEL,
        "revision": qwen3_ipc.REVISION,
        "manifest_sha256": qwen3_ipc.MANIFEST_SHA256,
        "runtime": dict(qwen3_ipc.MANIFEST["runtime"]),
        "isolation": "lpac-network-v1",
        "input_mode": "sealed-safetensors-v1",
        "max_input_tokens": 512,
        "max_new_tokens": 64,
    }
    parsed_inc = qwen3_ipc.parse_hello(hello, pid, max_input_tokens=512, max_new_tokens=64)
    assert parsed_inc == inc

    bad = dict(hello, isolation="untrusted-none")
    with pytest.raises(ValueError):
        qwen3_ipc.parse_hello(bad, pid, max_input_tokens=512, max_new_tokens=64)


def test_whistle_named_pipe_roundtrip_and_pid_enforcement():
    suffix = secrets.token_hex(4)
    pipe_name = whistle_ipc.pipe_name_server(os.getpid(), f"kinaiya-test-{suffix}")
    server_h = whistle_ipc.create_owner_named_pipe(pipe_name)
    errors: list[BaseException] = []
    received: list[bytes] = []

    def server_thread():
        try:
            whistle_ipc.accept_named_pipe(server_h, os.getpid())
            assert whistle_ipc.peer_pid(server_h, os.getpid()) == os.getpid()
            frame = whistle_ipc.read_frame_handle(server_h, 4096)
            received.append(frame)
            whistle_ipc.write_frame_handle(server_h, b'{"ok":true}', 4096)
            whistle_ipc.disconnect_named_pipe(server_h)
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=server_thread, daemon=True)
    t.start()
    try:
        client_h = whistle_ipc.connect_owner_named_pipe(pipe_name, os.getpid(), timeout_s=5.0)
        try:
            whistle_ipc.write_frame_handle(client_h, b'{"ping":1}', 4096)
            reply = whistle_ipc.read_frame_handle(client_h, 4096)
            assert reply == b'{"ok":true}'
        finally:
            whistle_ipc.close_named_pipe(client_h)
        t.join(timeout=5.0)
        assert not errors
        assert received == [b'{"ping":1}']
    finally:
        whistle_ipc.close_named_pipe(server_h)

    # Mismatched expected server PID must fail closed.
    pipe_name_bad = whistle_ipc.pipe_name_server(os.getpid(), f"kinaiya-bad-{suffix}")
    bad_h = whistle_ipc.create_owner_named_pipe(pipe_name_bad)

    def accept_any():
        try:
            whistle_ipc.accept_named_pipe(bad_h, os.getpid())
        except BaseException:
            pass

    t2 = threading.Thread(target=accept_any, daemon=True)
    t2.start()
    try:
        with pytest.raises((ValueError, OSError)):
            whistle_ipc.connect_owner_named_pipe(pipe_name_bad, os.getpid() + 99999, timeout_s=2.0)
    finally:
        whistle_ipc.close_named_pipe(bad_h)
        t2.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 4. Windows AF_UNIX + GGUF NativeLease
# ---------------------------------------------------------------------------


def test_win32_af_unix_loopback_peer_pid_and_reparse_check(tmp_path: Path):
    sock_path = tmp_path / "model.sock"
    listener = _bind_win32_af_unix_listener(sock_path)
    server_err: list[BaseException] = []

    def accept_and_echo():
        try:
            acc = _accept_win32_af_unix(listener)
            peer = owned_unix_http._Win32UnixSocket(acc)
            try:
                assert peer.peer_pid() == os.getpid()
                deadline = time.monotonic() + 3.0
                buf = bytearray()
                while time.monotonic() < deadline and b"PING" not in buf:
                    chunk = peer.recv_bytes(64)
                    if chunk:
                        buf.extend(chunk)
                    else:
                        time.sleep(0.01)
                assert bytes(buf) == b"PING"
                peer.send_all(b"PONG")
            finally:
                peer.close()
        except BaseException as exc:
            server_err.append(exc)

    t = threading.Thread(target=accept_and_echo, daemon=True)
    t.start()
    try:
        assert is_reparse_point(sock_path, allow_af_unix=False) is True
        assert is_reparse_point(sock_path, allow_af_unix=True) is False

        client = owned_unix_http._Win32UnixSocket()
        try:
            client.connect_path(sock_path, timeout=3.0)
            assert client.peer_pid() == os.getpid()
            client.send_all(b"PING")
            deadline = time.monotonic() + 3.0
            reply = bytearray()
            while time.monotonic() < deadline and len(reply) < 4:
                chunk = client.recv_bytes(64)
                if chunk:
                    reply.extend(chunk)
                else:
                    time.sleep(0.01)
            assert bytes(reply) == b"PONG"
        finally:
            client.close()
        t.join(timeout=3.0)
        assert not server_err
    finally:
        owned_unix_http._ws2.closesocket(listener)


async def test_gguf_native_lease_win32_handle_and_socket_validation(tmp_path: Path):
    sock_path = tmp_path / "gguf.sock"
    ready_file = tmp_path / "native_ready.txt"
    exe = Path(sys.executable)
    exe_bytes = exe.stat().st_size
    exe_sha = hashlib.sha256(exe.read_bytes()).hexdigest()
    pin = {"bytes": exe_bytes, "sha256": exe_sha}

    native_code = (
        "import ctypes, os, pathlib, sys, time\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "from packages.providers import owned_unix_http\n"
        "ws2 = owned_unix_http._ws2\n"
        "data = owned_unix_http._WSADATA()\n"
        "assert ws2.WSAStartup(0x0202, ctypes.byref(data)) == 0\n"
        "sock = ws2.WSASocketW(1, 1, 0, None, 0, 1)\n"
        "addr = owned_unix_http._SOCKADDR_UN(sun_family=1, sun_path=os.fsencode(sys.argv[1]))\n"
        "assert ws2.bind(sock, ctypes.byref(addr), ctypes.sizeof(addr)) == 0\n"
        "assert ws2.listen(sock, 4) == 0\n"
        "tmp_p = pathlib.Path(sys.argv[2] + '.tmp')\n"
        "tmp_p.write_text(str(os.getpid()), encoding='ascii')\n"
        "tmp_p.replace(sys.argv[2])\n"
        "for _ in range(2):\n"
        "    ws2.accept(sock, None, None)\n"
        "time.sleep(10)\n"
    )
    outer_code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1], sys.argv[2], sys.argv[3]])\n"
        "p.wait()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", outer_code, native_code, str(sock_path), str(ready_file)]
    )
    try:
        deadline = time.monotonic() + 10.0
        native_pid_text = ""
        while time.monotonic() < deadline:
            if ready_file.exists():
                native_pid_text = ready_file.read_text(encoding="ascii").strip()
                if native_pid_text:
                    break
            time.sleep(0.05)
        assert native_pid_text
        native_pid = int(native_pid_text)

        ident = capture_process_identity(proc.pid)
        assert ident is not None
        lease = NativeLease(proc.pid, ident.creation_time_100ns, pin, sock_path)
        assert lease.leader_current() is True
        observed = lease.observe(native_pid)
        assert native_pid in observed
        assert lease.check_socket() is not None

        client = owned_unix_http._Win32UnixSocket()
        try:
            client.connect_path(sock_path, timeout=3.0)
            lease.verify_peer(client)
            gguf_identity = WorkerIdentity("gguf", proc.pid, ident.creation_time_100ns)
            lease.bind(gguf_identity)
            lease.current(gguf_identity)
            with pytest.raises(ValueError):
                lease.current(WorkerIdentity("gguf", proc.pid, 1))
        finally:
            client.close()

        # Verify bad executable pin is rejected at verify_peer.
        bad_lease = NativeLease(
            proc.pid, ident.creation_time_100ns, {"bytes": 1, "sha256": "0" * 64}, sock_path
        )
        bad_lease.observe(native_pid)
        bad_client = owned_unix_http._Win32UnixSocket()
        try:
            bad_client.connect_path(sock_path, timeout=3.0)
            with pytest.raises(ValueError):
                bad_lease.verify_peer(bad_client)
        finally:
            bad_client.close()

        # Verify ordinary regular file is rejected as AF_UNIX socket.
        plain = tmp_path / "plain.sock"
        plain.write_bytes(b"not a socket")
        plain_lease = NativeLease(proc.pid, ident.creation_time_100ns, pin, plain)
        with pytest.raises(ValueError):
            plain_lease.check_socket()

        # Kill native child + outer process, then confirm extinction & forget.
        native_h = _win32_job.open_process_handle(native_pid, terminate=True)
        if native_h is not None:
            try:
                _win32_job.terminate_process_handle(native_h, 0)
            finally:
                _win32_job.close_handle(native_h)
        proc.kill()
        proc.wait(timeout=5)
        assert await lease.extinct() is True
        lease.forget()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_final_path_for_handle_nt_fallback_and_reparse_rejection(tmp_path: Path):
    import msvcrt
    from ctypes import wintypes

    from packages.providers import whistle_ipc

    target = tmp_path / "payload.bin"
    target.write_bytes(b"kinaiya-nt-fallback")
    fd = os.open(target, os.O_RDONLY)
    try:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
        drive = os.path.splitdrive(os.path.abspath(str(target)))[0] or None
        resolved = whistle_ipc._final_path_for_handle(handle, expected_drive=drive, allow_dos=False)
        assert os.path.normcase(str(resolved)) == os.path.normcase(str(target.resolve()))
    finally:
        os.close(fd)

    # Junction ancestor must be rejected fail-closed.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    junc_dir = tmp_path / "junc_dir"
    subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(junc_dir), str(real_dir)],
        capture_output=True,
        check=True,
        timeout=10,
    )
    try:
        junc_file = junc_dir / "nested.bin"
        (real_dir / "nested.bin").write_bytes(b"x")
        jfd = os.open(junc_file, os.O_RDONLY)
        try:
            jhandle = wintypes.HANDLE(msvcrt.get_osfhandle(jfd))
            jdrive = os.path.splitdrive(os.path.abspath(str(junc_file)))[0] or None
            resolved_j = whistle_ipc._final_path_for_handle(
                jhandle, expected_drive=jdrive, allow_dos=False
            )
            assert os.path.normcase(str(resolved_j)) == os.path.normcase(
                str((real_dir / "nested.bin").resolve())
            )
        finally:
            os.close(jfd)
        with pytest.raises(ValueError, match="reparse"):
            j_open = whistle_ipc._k32.CreateFileW(
                str(junc_dir),
                0x80 | 0x00100000,
                7,
                None,
                3,
                0x02000000 | 0x00200000,
                None,
            )
            assert j_open != whistle_ipc._INVALID_HANDLE
            try:
                whistle_ipc._final_path_for_handle(wintypes.HANDLE(j_open), allow_dos=False)
            finally:
                whistle_ipc._k32.CloseHandle(wintypes.HANDLE(j_open))
    finally:
        if junc_dir.exists():
            os.rmdir(junc_dir)

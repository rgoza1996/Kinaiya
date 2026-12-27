"""Challenger regression tests for Windows Phase 2 custody and transport boundaries."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest

if sys.platform != "win32":
    pytest.skip("Windows-only Phase 2 challenger regression tests", allow_module_level=True)

from core.platform.security import ensure_owner_dir
from packages.contracts import media
from packages.providers import owned_unix_http
from packages.resources import _win32_job
from packages.resources.media_cgroup import MediaCgroupPool
from packages.resources.media_processes import MediaLaunchBinding, MediaWorkerPool
from packages.resources.processes import WorkerSpec
from services.session.media_spool import MediaSpool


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


def _binding(index: int) -> MediaLaunchBinding:
    source_id = f"{index + 700:032x}"
    return MediaLaunchBinding(
        operation_id=f"{index + 7000:032x}",
        child_instance=f"{index + 70:032x}",
        source=media.MediaNativeRef(backend_id="a" * 32, receipt_id=source_id, sha256="b" * 64),
        source_id=source_id,
        consumer=media.MediaConsumerRef(consumer_id="c" * 32, generation=1),
        fence=media.MediaFence(
            session=media.MediaSession(session_id="session", thread_id="thread", epoch=1),
            source_revision=1,
            generation=1,
            lease_generation=1,
        ),
        binding_sha256=hashlib.sha256(f"challenger-{index}".encode()).hexdigest(),
    )


async def test_media_cgroup_pool_allows_concurrent_and_sequential_launches_with_grandchild(
    tmp_path: Path,
):
    """Regression: a MediaCgroupPool(capacity=2) must support >1 launch without Win32 job re-parenting failure."""
    cg_root = tmp_path / "cgroups"
    cg_root.mkdir()
    spool_root = tmp_path / "spool"
    ensure_owner_dir(spool_root)

    limits = _media_limits()
    cg_pool = MediaCgroupPool(cg_root, capacity=2)
    spool = MediaSpool(spool_root, limits)

    child_script = (
        "import argparse, msvcrt, os, subprocess, sys, time\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--control-in-handle', type=int, required=True)\n"
        "p.add_argument('--control-out-handle', type=int, required=True)\n"
        "p.add_argument('--source-handle', type=int, required=True)\n"
        "args = p.parse_args()\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "out_fd = msvcrt.open_osfhandle(args.control_out_handle, os.O_WRONLY | os.O_BINARY)\n"
        "os.write(out_fd, (str(gc.pid) + '\\n').encode('ascii'))\n"
        "time.sleep(60)\n"
    )
    spec = WorkerSpec(
        id="media-multi",
        argv=(sys.executable, "-B", "-c", child_script),
        cwd=tmp_path,
        startup_timeout_s=10.0,
        stop_timeout_s=1.5,
    )

    async def _retire_noop(binding, child):
        return True

    worker_pool = MediaWorkerPool(
        spec,
        limits,
        current=lambda b: True,
        retire_dependencies=_retire_noop,
    )
    src_bytes = b"RIFF1234"
    digest = hashlib.sha256(src_bytes).hexdigest()

    try:
        # Launch 1
        b1 = _binding(1)
        l1 = worker_pool.register(b1)
        s1 = cg_pool.create(l1)
        u1 = spool.reserve(b1.source_id, len(src_bytes))
        u1.append(0, 0, src_bytes, digest)
        u1.seal(len(src_bytes), digest)
        g1 = u1._open_child_grant(l1)

        p1 = await worker_pool.prepare(l1, g1, cgroup_scope=s1)
        c1 = await worker_pool.start_prepared(p1)
        gc1_pid = int((await asyncio.wait_for(c1.channel.recv_chunk(64), 5.0)).decode().strip())

        # Launch 2 concurrently inside the same MediaCgroupPool (capacity=2)
        b2 = _binding(2)
        l2 = worker_pool.register(b2)
        s2 = cg_pool.create(l2)
        u2 = spool.reserve(b2.source_id, len(src_bytes))
        u2.append(0, 0, src_bytes, digest)
        u2.seal(len(src_bytes), digest)
        g2 = u2._open_child_grant(l2)

        p2 = await worker_pool.prepare(l2, g2, cgroup_scope=s2)
        c2 = await worker_pool.start_prepared(p2)
        gc2_pid = int((await asyncio.wait_for(c2.channel.recv_chunk(64), 5.0)).decode().strip())

        # Retire Launch 1 while Launch 2 remains active
        worker_pool.fence(l1)
        await worker_pool.settle(l1)
        ret1 = s1.close_after_settle(l1)
        assert ret1.instance_id == s1._operation.instance_id

        h_gc1 = _win32_job.open_process_handle(gc1_pid)
        if h_gc1 is not None:
            try:
                assert _win32_job.wait_process_handle(h_gc1, 2000) is not None
            finally:
                _win32_job.close_handle(h_gc1)

        assert s2.snapshot().populated is True

        # Retire Launch 2
        worker_pool.fence(l2)
        await worker_pool.settle(l2)
        ret2 = s2.close_after_settle(l2)
        assert ret2.instance_id == s2._operation.instance_id

        h_gc2 = _win32_job.open_process_handle(gc2_pid)
        if h_gc2 is not None:
            try:
                assert _win32_job.wait_process_handle(h_gc2, 2000) is not None
            finally:
                _win32_job.close_handle(h_gc2)
    finally:
        await worker_pool.close()
        spool.close()
        cg_pool.close()


async def test_owned_unix_transport_rejects_junction_parent_directory():
    """Regression: OwnedUnixTransport must refuse AF_UNIX sockets under NTFS junction ancestors."""
    with tempfile.TemporaryDirectory(prefix="kny_") as td:
        short_tmp = Path(td)
        real_dir = short_tmp / "r"
        real_dir.mkdir()
        real_sock = real_dir / "s.sock"

        junc_dir = short_tmp / "j"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc_dir), str(real_dir)],
            check=True,
            capture_output=True,
        )
        junc_sock = junc_dir / "s.sock"

        ws2 = owned_unix_http._ws2
        data = owned_unix_http._WSADATA()
        assert ws2.WSAStartup(0x0202, ctypes.byref(data)) == 0
        listener = ws2.WSASocketW(1, 1, 0, None, 0, 1)
        assert listener != owned_unix_http._INVALID_SOCKET
        addr = owned_unix_http._SOCKADDR_UN(sun_family=1, sun_path=os.fsencode(str(real_sock)))
        assert ws2.bind(listener, ctypes.byref(addr), ctypes.sizeof(addr)) == 0
        assert ws2.listen(listener, 4) == 0

        mode = ctypes.c_ulong(1)
        ws2.ioctlsocket(listener, 0x8004667E, ctypes.byref(mode))
        stop_srv = False

        def accept_loop() -> None:
            while not stop_srv:
                acc = ws2.accept(listener, None, None)
                if acc == owned_unix_http._INVALID_SOCKET:
                    time.sleep(0.02)
                    continue
                peer = owned_unix_http._Win32UnixSocket(acc)
                try:
                    buf = bytearray()
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        chunk = peer.recv_bytes(4096)
                        if chunk:
                            buf.extend(chunk)
                            if b"\r\n\r\n" in buf:
                                break
                        else:
                            time.sleep(0.01)
                    body = b'{"status":"ok"}'
                    peer.send_all(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode(
                            "ascii"
                        )
                        + body
                    )
                finally:
                    peer.close()

        t = threading.Thread(target=accept_loop, daemon=True)
        t.start()
        try:

            async def verify_ok(peer: object) -> None:
                return None

            transport = owned_unix_http.OwnedUnixTransport(junc_sock, verify_ok)
            try:
                async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                    with pytest.raises((PermissionError, httpx.ConnectError, OSError)):
                        await client.get("http://localhost/health")
            finally:
                await transport.aclose()
        finally:
            stop_srv = True
            t.join(timeout=2.0)
            ws2.closesocket(listener)

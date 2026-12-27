"""Windows 11 integration tests for Phase 2 media pool, LPAC Named Pipe workers, and OwnedUnixTransport."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import importlib.util
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

if sys.platform != "win32":
    pytest.skip("Windows-only Phase 2 media/IPC integration tests", allow_module_level=True)

from core.platform.security import ensure_owner_dir
from packages.contracts import media
from packages.providers import owned_unix_http, whistle_ipc
from packages.resources import media_decoder
from packages.resources.media_cgroup import MediaCgroupPool
from packages.resources.media_processes import MediaLaunchBinding, MediaWorkerPool
from packages.resources.processes import WorkerManager, WorkerSpec
from services.session.media_spool import MediaSpool

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SOURCE_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt " + bytes(range(32))

_WIN32_MEDIA_CHILD = r"""
import argparse, json, msvcrt, os, pathlib, sys
parser = argparse.ArgumentParser()
parser.add_argument('--control-in-handle', type=int, required=True)
parser.add_argument('--control-out-handle', type=int, required=True)
parser.add_argument('--source-handle', type=int, required=True)
parser.add_argument('--marker', required=True)
args = parser.parse_args()

in_fd = msvcrt.open_osfhandle(args.control_in_handle, os.O_RDONLY | os.O_BINARY)
out_fd = msvcrt.open_osfhandle(args.control_out_handle, os.O_WRONLY | os.O_BINARY)
src_fd = msvcrt.open_osfhandle(args.source_handle, os.O_RDONLY | os.O_BINARY)

write_err = None
try:
    os.write(src_fd, b'forbidden')
except OSError as exc:
    write_err = exc.errno

os.lseek(src_fd, 0, os.SEEK_SET)
source_hex = os.read(src_fd, 4096).hex()
pathlib.Path(args.marker).write_bytes(b'ran')
report = {
    'pid': os.getpid(),
    'write_err': write_err,
    'source_hex': source_hex,
}
os.write(out_fd, json.dumps(report, sort_keys=True).encode('utf-8') + b'\n')

buf = b''
while True:
    chunk = os.read(in_fd, 4096)
    if not chunk:
        break
    buf += chunk
    while b'\n' in buf:
        line, buf = buf.split(b'\n', 1)
        if line == b'EXIT':
            os.write(out_fd, b'BYE\n')
            os.close(src_fd)
            os.close(out_fd)
            os.close(in_fd)
            raise SystemExit(0)
        os.write(out_fd, b'PONG\n' if line == b'PING' else line + b'\n')
"""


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


def _binding(index: int = 1) -> MediaLaunchBinding:
    source_id = f"{index + 200:032x}"
    return MediaLaunchBinding(
        operation_id=f"{index + 2000:032x}",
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
        binding_sha256=hashlib.sha256(f"win-integ-{index}".encode()).hexdigest(),
    )


async def _recv_line(channel) -> bytes:
    buf = bytearray()
    while not buf.endswith(b"\n"):
        part = await asyncio.wait_for(channel.recv_chunk(65536), 10.0)
        assert part, "media child channel closed unexpectedly"
        buf.extend(part)
    return bytes(buf[:-1])


async def test_media_worker_pool_and_cgroup_inherited_handles_end_to_end(tmp_path: Path):
    cg_root = tmp_path / "cgroups"
    cg_root.mkdir()
    spool_root = tmp_path / "spool"
    ensure_owner_dir(spool_root)
    marker = tmp_path / "child.ran"

    limits = _media_limits()
    cg_pool = MediaCgroupPool(cg_root, capacity=2)
    spool = MediaSpool(spool_root, limits)

    async def _retire_noop(binding, child):
        return True

    spec = WorkerSpec(
        id="win-media-child",
        argv=(sys.executable, "-B", "-c", _WIN32_MEDIA_CHILD, "--marker", str(marker)),
        cwd=tmp_path,
        startup_timeout_s=10.0,
        stop_timeout_s=1.0,
    )
    worker_pool = MediaWorkerPool(
        spec,
        limits,
        current=lambda b: True,
        retire_dependencies=_retire_noop,
    )
    try:
        binding = _binding(1)
        launch = worker_pool.register(binding)
        scope = cg_pool.create(launch)

        digest = hashlib.sha256(_SOURCE_BYTES).hexdigest()
        upload = spool.reserve(binding.source_id, len(_SOURCE_BYTES))
        upload.append(0, 0, _SOURCE_BYTES, digest)
        upload.seal(len(_SOURCE_BYTES), digest)
        grant = upload._open_child_grant(launch)

        prepared = await worker_pool.prepare(launch, grant, cgroup_scope=scope)
        child = await worker_pool.start_prepared(prepared)
        try:
            report = json.loads(await _recv_line(child.channel))
            assert isinstance(report["pid"], int) and report["pid"] > 0
            assert report["source_hex"] == _SOURCE_BYTES.hex()
            assert report["write_err"] is not None  # source handle is read-only
            assert marker.read_bytes() == b"ran"

            snap = scope.snapshot()
            assert snap.populated == 1
            assert snap.frozen is False

            await child.channel.send_chunk(b"PING\n")
            assert await _recv_line(child.channel) == b"PONG"
            await child.channel.send_chunk(b"EXIT\n")
            assert await _recv_line(child.channel) == b"BYE"
        finally:
            worker_pool.fence(launch)
            settlement = await worker_pool.settle(launch)
            assert settlement.state in ("retired", "settled", "fenced") or bool(settlement.bindings)
            retirement = scope.close_after_settle(launch)
            assert scope._closed is True
            assert retirement.instance_id == scope._operation.instance_id
    finally:
        await worker_pool.close()
        spool.close()
        cg_pool.close()


def test_media_decoder_pipe_channel_win32_handles(tmp_path: Path):
    if importlib.util.find_spec("av") is None:
        # Exercise media_decoder._PipeChannel over real inherited Win32 OS handles directly.
        from packages.resources._win32_job import close_handle, create_anonymous_pipe

        c2p_r, c2p_w = create_anonymous_pipe(inherit_read=False, inherit_write=False)
        p2c_r, p2c_w = create_anonymous_pipe(inherit_read=False, inherit_write=False)
        ch = None
        read_fd = write_fd = None
        try:
            import msvcrt

            ch = media_decoder._PipeChannel(p2c_r, c2p_w)
            ch.settimeout(2.0)
            ch.sendall(b"hello-pipe")
            read_fd = msvcrt.open_osfhandle(c2p_r, os.O_RDONLY | os.O_BINARY)
            write_fd = msvcrt.open_osfhandle(p2c_w, os.O_WRONLY | os.O_BINARY)
            assert os.read(read_fd, 64) == b"hello-pipe"
            os.write(write_fd, b"reply-pipe")
            assert ch.recv(64) == b"reply-pipe"
        finally:
            if read_fd is not None:
                os.close(read_fd)
            else:
                close_handle(c2p_r)
            if write_fd is not None:
                os.close(write_fd)
            else:
                close_handle(p2c_w)
            if ch is not None:
                ch.close()
            else:
                close_handle(p2c_r)
                close_handle(c2p_w)
        return

    # If PyAV is installed, validate media_decoder CLI argument enforcement too.
    res = subprocess.run(
        [sys.executable, "-m", "packages.resources.media_decoder"],
        capture_output=True,
        timeout=5,
    )
    assert res.returncode != 0


async def test_worker_manager_lpac_named_pipe_roundtrip_end_to_end(tmp_path: Path):
    suffix = secrets.token_hex(4)
    prefix = f"kinaiya-integ-{suffix}"
    worker_script = (
        "import json, os, sys\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "from packages.providers import whistle_ipc, whistle_isolation\n"
        "isolation = whistle_isolation.deny_network()\n"
        "parent_pid = os.getppid()\n"
        "h = whistle_ipc.create_owner_named_pipe("
        "whistle_ipc.pipe_name_server(os.getpid(), sys.argv[1]))\n"
        "try:\n"
        "    while True:\n"
        "        try:\n"
        "            whistle_ipc.accept_named_pipe(h, parent_pid)\n"
        "        except (OSError, ValueError):\n"
        "            continue\n"
        "        try:\n"
        "            whistle_ipc.write_frame_handle(h, json.dumps({'kind': 'hello', 'pid': os.getpid(), 'isolation': isolation}).encode(), 4096)\n"
        "            req = json.loads(whistle_ipc.read_frame_handle(h, 4096).decode())\n"
        "            whistle_ipc.write_frame_handle(h, json.dumps({'echo': req['msg']}).encode(), 4096)\n"
        "        finally:\n"
        "            whistle_ipc.disconnect_named_pipe(h)\n"
        "finally:\n"
        "    whistle_ipc.close_named_pipe(h)\n"
    )
    profile = f"Kinaiya.Whistle.Integ.{suffix}"
    from core.platform import win32_sandbox

    ac_sid = win32_sandbox._ensure_profile(profile, "Kinaiya Whistle Integration Test")
    spec = WorkerSpec(
        id="lpac_pipe_worker",
        argv=(sys.executable, "-B", "-c", worker_script, prefix),
        cwd=tmp_path,
        startup_timeout_s=15.0,
        stop_timeout_s=1.0,
        sandbox_profile=profile,
        sandbox_ro_dirs=(_REPO_ROOT, Path(sys.executable).parent),
        sandbox_rw_dirs=(tmp_path,),
    )

    observed_hello: list[dict] = []

    async def probe(worker_spec: WorkerSpec, process: object) -> bool:
        try:
            pname = whistle_ipc.pipe_name_client(process.pid, ac_sid, prefix)
            h = await asyncio.to_thread(
                whistle_ipc.connect_owner_named_pipe, pname, process.pid, timeout_s=0.5
            )
            stream = whistle_ipc.Win32PipeStream(h)
            try:
                hello_raw = await whistle_ipc.receive_frame(stream, 4096)
                hello = json.loads(hello_raw.decode("utf-8"))
                observed_hello.append(hello)
                await whistle_ipc.send_frame(stream, json.dumps({"msg": "probe"}).encode(), 4096)
                reply = json.loads((await whistle_ipc.receive_frame(stream, 4096)).decode("utf-8"))
                return reply == {"echo": "probe"}
            finally:
                stream.close()
                await stream.wait_closed()
        except Exception:
            return False

    manager = WorkerManager([spec], readiness=probe)
    try:
        started = await manager.start("lpac_pipe_worker")
        assert started["ok"] is True, started
        assert observed_hello
        assert observed_hello[-1]["isolation"] == "lpac-network-v1"
        assert observed_hello[-1]["pid"] == started["pid"]

        # Second client exchange over Named Pipe with LPAC worker.
        pname = whistle_ipc.pipe_name_client(started["pid"], ac_sid, prefix)
        h2 = await asyncio.to_thread(
            whistle_ipc.connect_owner_named_pipe, pname, started["pid"], timeout_s=2.0
        )
        stream2 = whistle_ipc.Win32PipeStream(h2)
        try:
            hello2 = json.loads((await whistle_ipc.receive_frame(stream2, 4096)).decode("utf-8"))
            assert hello2["isolation"] == "lpac-network-v1"
            await whistle_ipc.send_frame(stream2, json.dumps({"msg": "ping-win32"}).encode(), 4096)
            resp2 = json.loads((await whistle_ipc.receive_frame(stream2, 4096)).decode("utf-8"))
            assert resp2 == {"echo": "ping-win32"}
        finally:
            stream2.close()
            await stream2.wait_closed()
    finally:
        await manager.close()
        win32_sandbox._delete_profile_quiet(profile)


async def test_owned_unix_transport_http_roundtrip_and_verifier_gate(tmp_path: Path):
    sock_path = tmp_path / "http.sock"
    ws2 = owned_unix_http._ws2
    data = owned_unix_http._WSADATA()
    assert ws2.WSAStartup(0x0202, ctypes.byref(data)) == 0
    listener = ws2.WSASocketW(1, 1, 0, None, 0, 1)
    assert listener != owned_unix_http._INVALID_SOCKET
    addr = owned_unix_http._SOCKADDR_UN(sun_family=1, sun_path=os.fsencode(str(sock_path)))
    assert ws2.bind(listener, ctypes.byref(addr), ctypes.sizeof(addr)) == 0
    assert ws2.listen(listener, 4) == 0

    received_requests: list[bytes] = []
    server_errors: list[BaseException] = []

    def serve_once(respond: bool):
        try:
            acc = ws2.accept(listener, None, None)
            assert acc != owned_unix_http._INVALID_SOCKET
            peer = owned_unix_http._Win32UnixSocket(acc)
            try:
                deadline = time.monotonic() + 3.0
                buf = bytearray()
                while time.monotonic() < deadline:
                    try:
                        chunk = peer.recv_bytes(
                            4096, timeout=max(0.05, deadline - time.monotonic())
                        )
                    except TimeoutError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                    if b"\r\n\r\n" in buf:
                        break
                received_requests.append(bytes(buf))
                if respond:
                    body = b'{"status":"ok","transport":"win32_af_unix"}'
                    resp = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode(
                            "ascii"
                        )
                        + body
                    )
                    peer.send_all(resp)
            finally:
                peer.close()
        except BaseException as exc:
            server_errors.append(exc)

    t1 = threading.Thread(target=serve_once, args=(True,), daemon=True)
    t1.start()
    try:

        async def verify_ok(peer):
            assert peer.peer_pid() == os.getpid()

        transport = owned_unix_http.OwnedUnixTransport(sock_path, verify_ok)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            resp = await client.get("http://localhost/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok", "transport": "win32_af_unix"}
        assert not transport.cleanup_pending
        t1.join(timeout=3.0)
        assert not server_errors
        assert b"GET /health HTTP/1.1" in received_requests[0]

        # Verifier refusal must close socket before any HTTP bytes are sent.
        received_requests.clear()
        t2 = threading.Thread(target=serve_once, args=(False,), daemon=True)
        t2.start()

        async def verify_reject(peer):
            assert peer.peer_pid() == os.getpid()
            raise ValueError("foreign peer rejected")

        bad_transport = owned_unix_http.OwnedUnixTransport(sock_path, verify_reject)
        async with httpx.AsyncClient(transport=bad_transport, trust_env=False) as client:
            with pytest.raises(ValueError, match="foreign peer rejected"):
                await client.post("http://localhost/secret", json={"token": "private"})
        assert not bad_transport.cleanup_pending
        t2.join(timeout=3.0)
        assert not server_errors
        assert received_requests == [b""]
    finally:
        ws2.closesocket(listener)


def _inspect_dacl_aces(
    path: Path, *, is_dir: bool
) -> tuple[int, bytes, list[tuple[int, int, bytes]]]:
    """Return (sd_control, owner_sid_bytes, [(ace_type, mask, sid_bytes), ...]) via GetSecurityInfo."""
    from ctypes import wintypes

    from core.platform import security

    def _sid_bytes(sid_ptr: ctypes.c_void_p) -> bytes:
        length = security._advapi32.GetLengthSid(sid_ptr)
        return ctypes.string_at(sid_ptr, length)

    class _AccessAllowedAce(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
            ("Mask", wintypes.DWORD),
        ]

    handle = security._open_security_handle(
        path,
        desired_access=security._READ_CONTROL | security._FILE_READ_ATTRIBUTES,
        is_dir=is_dir,
    )
    sd = ctypes.c_void_p()
    try:
        owner_ptr = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        rc = security._advapi32.GetSecurityInfo(
            handle,
            security._SE_FILE_OBJECT,
            security._OWNER_SECURITY_INFORMATION | security._DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_ptr),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        assert rc == 0, f"GetSecurityInfo failed for {path}: {rc}"
        control = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        assert security._advapi32.GetSecurityDescriptorControl(
            sd, ctypes.byref(control), ctypes.byref(revision)
        )
        size_info = security._ACL_SIZE_INFORMATION_STRUCT()
        assert security._advapi32.GetAclInformation(
            dacl,
            ctypes.byref(size_info),
            ctypes.sizeof(size_info),
            security._ACL_SIZE_INFORMATION,
        )
        aces: list[tuple[int, int, bytes]] = []
        for idx in range(size_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            assert security._advapi32.GetAce(dacl, idx, ctypes.byref(ace_ptr))
            ace = ctypes.cast(ace_ptr, ctypes.POINTER(_AccessAllowedAce)).contents
            sid_ptr = ctypes.c_void_p(ace_ptr.value + 8)
            aces.append((ace.AceType, int(ace.Mask), _sid_bytes(sid_ptr)))
        return int(control.value), _sid_bytes(owner_ptr), aces
    finally:
        if sd.value:
            security._kernel32.LocalFree(sd)
        security._kernel32.CloseHandle(handle)


async def test_appcontainer_worker_staging_verify_sandbox_acl_and_pipe_cancelioex(tmp_path: Path):
    from core.platform import win32_sandbox
    from core.platform.security import SecurityBoundaryError

    suffix = secrets.token_hex(4)
    profile = f"Kinaiya.Whistle.Stage.{suffix}"
    ac_sid = win32_sandbox._ensure_profile(profile, "Kinaiya Whistle/Qwen3 Staging Test")

    workspace = tmp_path / "workspace"
    assets_root = tmp_path / "outside_assets"
    socket_dir = tmp_path / "socket_dir"
    ensure_owner_dir(workspace)
    ensure_owner_dir(assets_root, inherit_children=True)
    ensure_owner_dir(socket_dir)
    win32_sandbox._grant_sid_access(
        socket_dir,
        ac_sid,
        win32_sandbox._FILE_RWX_DELETE_NO_DC,
        is_dir=True,
        inherit=True,
        fail_if_unwritable=True,
    )

    # verify_sandbox_acl accepts owner + explicit ac_sid, and rejects broad principals.
    whistle_ipc.verify_sandbox_acl(
        socket_dir, is_dir=True, allowed_sids=(ac_sid,), label="socket_dir"
    )
    assert whistle_ipc.private_directory(socket_dir, allowed_sids=(ac_sid,)) == socket_dir

    broad_dir = tmp_path / "broad_everyone_dir"
    broad_dir.mkdir()
    icacls_res = subprocess.run(
        ["icacls", str(broad_dir), "/grant", "*S-1-1-0:(OI)(CI)(RX)"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert icacls_res.returncode == 0, icacls_res.stderr
    with pytest.raises(SecurityBoundaryError):
        whistle_ipc.verify_sandbox_acl(
            broad_dir, is_dir=True, allowed_sids=(ac_sid,), label="broad_dir"
        )
    with pytest.raises(SecurityBoundaryError):
        whistle_ipc.private_directory(broad_dir, allowed_sids=(ac_sid,))

    # Prepare Whistle test weights + real DLL copy (python3.dll) + 7 Qwen3 synthetic assets.
    weights_path = assets_root / "whistle_weights.bin"
    weights_bytes = b"WHISTLE-WEIGHTS-" + secrets.token_bytes(64)
    weights_path.write_bytes(weights_bytes)

    src_dll = Path(sys.base_prefix) / "python3.dll"
    if not src_dll.is_file():
        src_dll = Path(sys.executable).parent / "python3.dll"
    lib_path = assets_root / "needle_stub.dll"
    lib_bytes = src_dll.read_bytes()
    lib_path.write_bytes(lib_bytes)

    qwen_dir = assets_root / "qwen3_model"
    qwen_dir.mkdir()
    from packages.providers import qwen3_assets

    qwen_manifest_assets: dict[str, dict[str, object]] = {}
    for name in qwen3_assets.ASSET_NAMES:
        payload = f"qwen3-{name}-".encode() + secrets.token_bytes(16)
        (qwen_dir / name).write_bytes(payload)
        qwen_manifest_assets[name] = {
            "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }

    report_path = socket_dir / "probe_result.json"
    ac_script = (
        "import hashlib, json, os, pathlib, sys\n"
        f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
        "from packages.providers import qwen3_assets, qwen3_ipc, whistle_assets, "
        "whistle_ipc, whistle_worker\n"
        "sock_dir = pathlib.Path(sys.argv[1])\n"
        "workspace = pathlib.Path(sys.argv[2])\n"
        "weights_p = pathlib.Path(sys.argv[3])\n"
        "lib_p = pathlib.Path(sys.argv[4])\n"
        "qwen_dir = pathlib.Path(sys.argv[5])\n"
        "report_p = pathlib.Path(sys.argv[6])\n"
        "qwen_pins = json.loads(sys.argv[7])\n"
        "w_pin = json.loads(sys.argv[8])\n"
        "l_pin = json.loads(sys.argv[9])\n"
        "priv = whistle_ipc.private_directory(sock_dir)\n"
        "ac = whistle_ipc.current_appcontainer_sid()\n"
        "assert ac is not None, 'expected AppContainer SID'\n"
        "with whistle_assets.sealed_asset(weights_p, w_pin, workspace, stage_root=priv) as wfd:\n"
        "    assert os.read(wfd, len(b'WHISTLE-WEIGHTS-')) == b'WHISTLE-WEIGHTS-'\n"
        "    whistle_ipc.verify_sandbox_acl(wfd, is_dir=False, allowed_sids=(ac,), label='wfd')\n"
        "    staged_bins = list(priv.glob('kinaiya-asset-*/asset.bin'))\n"
        "    assert len(staged_bins) == 1\n"
        "    try:\n"
        "        staged_bins[0].unlink()\n"
        "        raise AssertionError('pinned whistle stage_file unlink should fail')\n"
        "    except PermissionError:\n"
        "        pass\n"
        "assert not list(priv.glob('kinaiya-asset-*')), 'whistle stage dir leaked'\n"
        "qwen3_assets.MANIFEST['assets'] = qwen_pins\n"
        "snap = qwen3_ipc.snapshot_path(priv, os.getpid())\n"
        "assert snap == priv / f'model-{os.getpid()}'\n"
        "with qwen3_assets.sealed_model(qwen_dir, workspace, snap) as sealed_dir:\n"
        "    assert sealed_dir == snap\n"
        "    whistle_ipc.verify_sandbox_acl(sealed_dir, is_dir=True, allowed_sids=(ac,))\n"
        "    for fname in qwen3_assets.ASSET_NAMES:\n"
        "        f = sealed_dir / fname\n"
        "        assert f.is_file()\n"
        "        whistle_ipc.verify_sandbox_acl(f, is_dir=False, allowed_sids=(ac,))\n"
        "assert not snap.exists(), 'qwen3 snapshot leaked'\n"
        "whistle_assets.MANIFEST['weights'] = w_pin\n"
        "whistle_assets.MANIFEST['library'] = l_pin\n"
        "sys.argv = ['whistle_worker', '--socket-dir', str(priv), '--weights', str(weights_p), "
        "'--library', str(lib_p), '--workspace', str(workspace)]\n"
        "worker_stage_err = None\n"
        "try:\n"
        "    whistle_worker.main()\n"
        "except AttributeError as exc:\n"
        "    worker_stage_err = str(exc)\n"
        "assert worker_stage_err and 'needle_load' in worker_stage_err, worker_stage_err\n"
        "assert len(list(priv.glob('kinaiya-asset-*'))) <= 1, 'whistle_worker stage dir leaked'\n"
        "tmp_rep = report_p.with_suffix('.tmp')\n"
        "tmp_rep.write_text(json.dumps({'ok': True, 'err': worker_stage_err}), encoding='utf-8')\n"
        "tmp_rep.replace(report_p)\n"
        "import time; time.sleep(10)\n"
    )
    w_pin = {"bytes": len(weights_bytes), "sha256": hashlib.sha256(weights_bytes).hexdigest()}
    l_pin = {"bytes": len(lib_bytes), "sha256": hashlib.sha256(lib_bytes).hexdigest()}
    spec = WorkerSpec(
        id="ac_staging_probe",
        argv=(
            sys.executable,
            "-B",
            "-c",
            ac_script,
            str(socket_dir),
            str(workspace),
            str(weights_path),
            str(lib_path),
            str(qwen_dir),
            str(report_path),
            json.dumps(qwen_manifest_assets),
            json.dumps(w_pin),
            json.dumps(l_pin),
        ),
        cwd=socket_dir,
        startup_timeout_s=15.0,
        stop_timeout_s=1.0,
        sandbox_profile=profile,
        sandbox_ro_dirs=(_REPO_ROOT, Path(sys.executable).parent, assets_root),
        sandbox_rw_dirs=(socket_dir,),
    )

    async def probe_done(_spec: WorkerSpec, _proc: object) -> bool:
        return report_path.exists() and bool(report_path.read_text(encoding="utf-8").strip())

    manager = WorkerManager([spec], readiness=probe_done)
    try:
        started = await manager.start("ac_staging_probe")
        if not started["ok"]:
            managed = manager._workers["ac_staging_probe"]
            out_tail = bytes(managed.stdout_tail).decode("utf-8", "replace")
            err_tail = bytes(managed.stderr_tail).decode("utf-8", "replace")
            raise AssertionError(f"{started}\nstdout={out_tail!r}\nstderr={err_tail!r}")
        payload = json.loads(report_path.read_text(encoding="utf-8"))
        assert payload["ok"] is True
        assert "needle_load" in payload["err"]
    finally:
        await manager.close()
        win32_sandbox._delete_profile_quiet(profile)

    # Verify Win32PipeStream.close() uses CancelIoEx to unblock an active read_frame().
    pipe_name = whistle_ipc.pipe_name_server(os.getpid(), f"kinaiya-cancel-{suffix}")
    srv = whistle_ipc.create_owner_named_pipe(pipe_name)
    cli = whistle_ipc.connect_owner_named_pipe(pipe_name, os.getpid(), timeout_s=2.0)
    whistle_ipc.accept_named_pipe(srv, os.getpid())
    stream = whistle_ipc.Win32PipeStream(cli)
    try:
        read_task = asyncio.create_task(whistle_ipc.receive_frame(stream, 4096))
        await asyncio.sleep(0.15)
        t0 = time.monotonic()
        stream.close()
        with pytest.raises((EOFError, OSError)):
            await asyncio.wait_for(read_task, timeout=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"CancelIoEx took too long to unblock read_frame: {elapsed:.2f}s"
        await asyncio.wait_for(stream.wait_closed(), timeout=2.0)
    finally:
        stream.close()
        whistle_ipc.close_named_pipe(srv)


def test_gguf_worker_main_win32_staged_dir_retains_ac_sid_rx_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from types import SimpleNamespace

    from core.platform import security, win32_sandbox
    from packages.providers import gguf_worker
    from packages.resources import _win32_job

    workspace = tmp_path / "workspace"
    socket_dir = tmp_path / "socket_dir"
    assets_dir = tmp_path / "outside_gguf"
    ensure_owner_dir(workspace)
    ensure_owner_dir(socket_dir)
    ensure_owner_dir(socket_dir / "ipc")
    ensure_owner_dir(assets_dir)

    runtime_src = assets_dir / "llama-server"
    model_src = assets_dir / "model.gguf"
    runtime_bytes = b"GGUF-SERVER-PAYLOAD-" + secrets.token_bytes(32)
    model_bytes = b"GGUF-MODEL-PAYLOAD-" + secrets.token_bytes(64)
    runtime_src.write_bytes(runtime_bytes)
    model_src.write_bytes(model_bytes)
    from core.platform.security import harden_owner_only

    harden_owner_only(runtime_src, is_dir=False)
    harden_owner_only(model_src, is_dir=False)

    manifest_obj = {
        "version": 1,
        "profile": "test-profile",
        "model": "test-model",
        "alias": "test-alias",
        "assets": [
            {
                "path": str(model_src),
                "guest": "/model.gguf",
                "bytes": len(model_bytes),
                "sha256": hashlib.sha256(model_bytes).hexdigest(),
            },
            {
                "path": str(runtime_src),
                "guest": "/runtime/llama-server",
                "bytes": len(runtime_bytes),
                "sha256": hashlib.sha256(runtime_bytes).hexdigest(),
            },
        ],
        "sampling": {
            "temperature": 0.7,
            "top_p": 0.9,
            "top_k": 40,
            "min_p": 0.05,
            "presence_penalty": 0.0,
            "repeat_penalty": 1.1,
        },
    }
    manifest_raw = json.dumps(manifest_obj).encode("utf-8")
    manifest_path = assets_dir / "manifest.json"
    manifest_path.write_bytes(manifest_raw)
    harden_owner_only(manifest_path, is_dir=False)

    observed: dict[str, object] = {}
    orig_spawn = _win32_job.spawn_suspended_process
    user_sid = security.current_user_sid()

    def spy_spawn(argv, **kwargs):
        profile_name = kwargs["appcontainer_profile"]
        ro_dirs = kwargs.get("appcontainer_ro_dirs", ())
        assert len(ro_dirs) == 1
        staged_dir = Path(ro_dirs[0])
        ac_sid = win32_sandbox._ensure_profile(profile_name, "Kinaiya GGUF PureSandbox")

        runtime_dir = staged_dir / "runtime"
        staged_model = staged_dir / "model.gguf"
        staged_server = runtime_dir / "llama-server"
        for target, is_dir in (
            (staged_dir, True),
            (runtime_dir, True),
            (staged_model, False),
            (staged_server, False),
        ):
            ctrl, owner, aces = _inspect_dacl_aces(target, is_dir=is_dir)
            if target == staged_dir:
                assert ctrl & security._SE_DACL_PROTECTED, f"SE_DACL_PROTECTED missing on {target}"
            assert owner == user_sid
            whistle_ipc.verify_sandbox_acl(
                target, is_dir=is_dir, allowed_sids=(ac_sid,), label=str(target)
            )
            ac_masks = [
                mask
                for ace_type, mask, sid in aces
                if ace_type == security._ACCESS_ALLOWED_ACE_TYPE and sid == ac_sid
            ]
            assert ac_masks, f"ac_sid ACE stripped on {target}; aces={aces}"
            assert any(
                (mask & win32_sandbox._FILE_RX) == win32_sandbox._FILE_RX for mask in ac_masks
            ), f"ac_sid missing _FILE_RX on {target}; masks={[hex(m) for m in ac_masks]}"

        observed["checked"] = True
        # Launch a real AppContainer Python process using the exact staged_dir & profile_name
        # to prove AppContainer can actually read the staged files inside staged_dir.
        read_probe = (
            "from pathlib import Path; "
            f"m = Path({str(staged_model)!r}).read_bytes(); "
            f"s = Path({str(staged_server)!r}).read_bytes(); "
            f"assert m == {model_bytes!r} and s == {runtime_bytes!r}"
        )
        return orig_spawn([sys.executable, "-B", "-c", read_probe], **kwargs)

    monkeypatch.setattr(_win32_job, "spawn_suspended_process", spy_spawn)
    monkeypatch.setattr(_win32_job, "set_process_affinity_count", lambda _count: None)

    args = SimpleNamespace(
        manifest=str(manifest_path),
        manifest_sha256=hashlib.sha256(manifest_raw).hexdigest(),
        cpu_count=1,
        memory_bytes=512 * 1024 * 1024,
        ctx_size=512,
        max_new_tokens=32,
    )
    gguf_worker._main_win32(args, socket_dir, workspace)
    assert observed.get("checked") is True
    assert not (socket_dir / "staged").exists()

"""Resources-owned direct Qwen3 CPU dialogue child; only framed private Unix/Named-Pipe IPC.

Fixed worker contract: the listener is created before the network fence, the
sealed snapshot is prepared before RLIMIT_FSIZE(0,0), and the optional native
runtime is imported and loaded only after both fences. No cumulative CPU cap
applies to this resident child; the parent owns every deadline.
"""

import argparse
import os
import secrets
import socket
import stat
import sys
import tempfile
from contextlib import closing

from packages.providers import qwen3_ipc
from packages.providers.qwen3_ipc import (
    MAX_EVENTS,
    MAX_FRAME_BYTES,
    MAX_REQUEST_BYTES,
    MAX_TEXT_BYTES,
    decode_json,
    encode_json,
    event_message,
    parse_request,
    peer_pid,
    private_directory,
    read_frame,
    socket_path,
    write_frame,
)
from packages.providers.whistle_isolation import deny_network

IS_WINDOWS = sys.platform == "win32"
if not IS_WINDOWS:
    import resource

INPUT_MODE = "sealed-safetensors-v1"
MAX_WIRE_BYTES = 2 * 1024 * 1024


def _producer_live(engine):
    try:
        probe = getattr(engine, "producer_alive", None)
        # An unavailable or malformed probe cannot confirm native cleanup.
        return probe() is not False if callable(probe) else True
    except Exception:
        return True


def _serve_connection(
    engine,
    incarnation,
    isolation,
    runtime,
    max_input_tokens,
    max_new_tokens,
    read_fn,
    write_fn,
):
    from packages.providers.qwen3_backend import (
        Qwen3GenerationError,
        Qwen3InputLimitError,
        Qwen3OutputLimitError,
    )

    wire_bytes = 0

    def send(event):
        nonlocal wire_bytes
        raw = encode_json(event, MAX_FRAME_BYTES)
        if wire_bytes + len(raw) + 4 > MAX_WIRE_BYTES:
            raise Qwen3OutputLimitError("Qwen3 stream exceeds its wire bound")
        wire_bytes += len(raw) + 4
        write_fn(raw)

    hello = {
        "version": qwen3_ipc.VERSION,
        "kind": "hello",
        "pid": os.getpid(),
        "incarnation": incarnation,
        "profile": qwen3_ipc.PROFILE,
        "model": qwen3_ipc.MODEL,
        "revision": qwen3_ipc.REVISION,
        "manifest_sha256": qwen3_ipc.MANIFEST_SHA256,
        "runtime": dict(runtime),
        "isolation": isolation,
        "input_mode": INPUT_MODE,
        "max_input_tokens": max_input_tokens,
        "max_new_tokens": max_new_tokens,
    }
    send(hello)
    request = parse_request(decode_json(read_fn(MAX_REQUEST_BYTES), MAX_REQUEST_BYTES), incarnation)
    nonce = request["nonce"]
    if request["kind"] == "probe":
        ready = event_message("ready", os.getpid(), incarnation, nonce)
        send(ready)
        return
    seq, decoded_total = 0, 0
    try:
        terminal = None
        with closing(engine.generate(request["messages"])) as generation:
            for item in generation:
                kind = item.get("kind") if isinstance(item, dict) else None
                if kind == "delta":
                    text = item.get("text")
                    size = len(text.encode("utf-8")) if isinstance(text, str) else 0
                    if (
                        not isinstance(text, str)
                        or not 1 <= size <= qwen3_ipc.MAX_DELTA_BYTES
                        or seq >= MAX_EVENTS - 1
                    ):
                        raise Qwen3OutputLimitError("Invalid bounded Qwen text delta")
                    decoded_total += size
                    if decoded_total > MAX_TEXT_BYTES:
                        raise Qwen3OutputLimitError("Qwen3 output exceeds its text bound")
                    send(
                        event_message("delta", os.getpid(), incarnation, nonce, seq=seq, text=text)
                    )
                    seq += 1
                elif kind == "done":
                    terminal = item
                    break
                else:
                    raise Qwen3GenerationError("Qwen3 emitted no terminal result")
        if _producer_live(engine):
            os._exit(1)
        if terminal is None:
            raise Qwen3GenerationError("Qwen3 emitted no terminal result")
        event = event_message(
            "done",
            os.getpid(),
            incarnation,
            nonce,
            seq=seq,
            finish_reason=terminal["finish_reason"],
            input_tokens=terminal["input_tokens"],
            output_tokens=terminal["output_tokens"],
        )
        qwen3_ipc.parse_event(
            event,
            os.getpid(),
            incarnation,
            nonce,
            seq=seq,
            max_input_tokens=max_input_tokens,
            max_new_tokens=max_new_tokens,
        )
        send(event)
    except (OSError, EOFError):
        raise
    except Exception as exc:
        if _producer_live(engine):
            os._exit(1)
        code = (
            "input_limit"
            if isinstance(exc, Qwen3InputLimitError)
            else "output_limit"
            if isinstance(exc, Qwen3OutputLimitError)
            else "generation_failed"
        )
        try:
            send(event_message("error", os.getpid(), incarnation, nonce, seq=seq, code=code))
        except (OSError, EOFError, ValueError):
            pass


def serve(
    directory,
    engine,
    incarnation,
    isolation,
    listener,
    parent_pid,
    runtime,
    max_input_tokens=2048,
    max_new_tokens=128,
):
    while True:
        connection, _ = listener.accept()
        with connection:
            try:
                peer_pid(connection, parent_pid)
                fd = connection.fileno()
                _serve_connection(
                    engine,
                    incarnation,
                    isolation,
                    runtime,
                    max_input_tokens,
                    max_new_tokens,
                    lambda limit, f=fd: read_frame(f, limit),
                    lambda raw, f=fd: write_frame(f, raw, MAX_FRAME_BYTES),
                )
            except (OSError, EOFError, ValueError):
                if _producer_live(engine):
                    os._exit(1)
                continue
            finally:
                if _producer_live(engine):
                    os._exit(1)


def _serve_win32(
    engine,
    incarnation,
    isolation,
    pipe_handle,
    parent_pid,
    runtime,
    max_input_tokens=2048,
    max_new_tokens=128,
):
    from packages.providers.whistle_ipc import (
        accept_named_pipe,
        disconnect_named_pipe,
        read_frame_handle,
        write_frame_handle,
    )

    while True:
        try:
            accept_named_pipe(pipe_handle, parent_pid)
        except (OSError, ValueError):
            continue
        try:
            _serve_connection(
                engine,
                incarnation,
                isolation,
                runtime,
                max_input_tokens,
                max_new_tokens,
                lambda limit: read_frame_handle(pipe_handle, limit),
                lambda raw: write_frame_handle(pipe_handle, raw, MAX_FRAME_BYTES),
            )
        except (OSError, EOFError, ValueError):
            if _producer_live(engine):
                os._exit(1)
            continue
        finally:
            try:
                disconnect_named_pipe(pipe_handle)
            except OSError:
                pass
            if _producer_live(engine):
                os._exit(1)


def _run_win32_worker(args, directory, parent_pid, limits):
    from packages.providers.whistle_ipc import (
        close_named_pipe,
        create_owner_named_pipe,
        pipe_name_server,
    )
    from packages.resources._win32_job import set_process_affinity_count

    set_process_affinity_count(args.cpu_count)
    pipe_handle = create_owner_named_pipe(pipe_name_server(os.getpid(), "kinaiya-qwen3"))
    try:
        isolation = deny_network()
        from packages.providers.qwen3_assets import sealed_model, validate_runtime

        snapshot = qwen3_ipc.snapshot_path(directory, os.getpid())
        with sealed_model(args.model_dir, args.workspace, snapshot) as sealed:
            tempfile.tempdir = str(directory)
            os.environ["TORCHINDUCTOR_CACHE_DIR"] = str(directory)
            runtime = validate_runtime()
            from packages.providers.qwen3_backend import Qwen3Engine

            engine = Qwen3Engine(
                sealed,
                max_input_tokens=limits["max_input_tokens"],
                max_new_tokens=limits["max_new_tokens"],
            )
            _serve_win32(
                engine,
                secrets.token_hex(32),
                isolation,
                pipe_handle,
                parent_pid,
                runtime,
                limits["max_input_tokens"],
                limits["max_new_tokens"],
            )
    finally:
        close_named_pipe(pipe_handle)


def main():
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket-dir", required=True)
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--cpu-count", type=int, default=2)
    parser.add_argument("--memory-bytes", type=int, default=16 * 1024**3)
    parser.add_argument("--max-input-tokens", type=int, default=2048)
    parser.add_argument("--max-new-tokens", type=int, default=128)
    args = parser.parse_args()
    limits = qwen3_ipc.validate_limits(args.max_input_tokens, args.max_new_tokens)
    if args.cpu_count != 2:
        raise ValueError("Qwen3 worker requires exactly two CPUs")
    if not 8 * 1024**3 <= args.memory_bytes <= 32 * 1024**3:
        raise ValueError("Qwen3 address-space limit must be 8..32 GiB")
    directory = private_directory(args.socket_dir)
    parent_pid = os.getppid()
    if IS_WINDOWS:
        _run_win32_worker(args, directory, parent_pid, limits)
        return

    cpus = sorted(os.sched_getaffinity(0))[: args.cpu_count]
    if len(cpus) != args.cpu_count:
        raise ValueError("Qwen3 requires two available CPUs")
    os.sched_setaffinity(0, cpus)
    resource.setrlimit(resource.RLIMIT_AS, (args.memory_bytes, args.memory_bytes))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    path = socket_path(directory, os.getpid())
    if path.exists():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("Unsafe Qwen3 socket entry")
        path.unlink()
    os.umask(0o077)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        listener.listen(8)
        isolation = deny_network()
        from packages.providers.qwen3_assets import sealed_model, validate_runtime

        snapshot = qwen3_ipc.snapshot_path(directory, os.getpid())
        with sealed_model(args.model_dir, args.workspace, snapshot) as sealed:
            tempfile.tempdir = str(directory)
            os.environ["TORCHINDUCTOR_CACHE_DIR"] = str(directory)
            resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
            runtime = validate_runtime()
            from packages.providers.qwen3_backend import Qwen3Engine

            engine = Qwen3Engine(
                sealed,
                max_input_tokens=limits["max_input_tokens"],
                max_new_tokens=limits["max_new_tokens"],
            )
            serve(
                directory,
                engine,
                secrets.token_hex(32),
                isolation,
                listener,
                parent_pid,
                runtime,
                limits["max_input_tokens"],
                limits["max_new_tokens"],
            )


if __name__ == "__main__":
    main()

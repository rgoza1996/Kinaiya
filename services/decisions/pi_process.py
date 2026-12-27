"""Pinned Bubblewrap / Win32 AppContainer mounts and local process custody for a selected Pi SDK."""

import asyncio
import os
import stat
from contextlib import ExitStack
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from core.extensions.sandbox import BWRAP_BIN
from core.platform.fs import (
    IS_WINDOWS,
    has_reparse_point_ancestor,
    is_reparse_point,
    open_dir_nofollow,
    open_nofollow,
    scandir_dir,
)
from core.platform.locking import lock_fd, unlock_fd
from core.platform.security import (
    SecurityBoundaryError,
    ensure_owner_dir,
    harden_owner_only,
    is_upgradeable_owner_fd,
    verify_owner_only,
)
from packages.agent_adapters.pi_sdk import MAX_FRAME_BYTES, PI_SDK_PEER


class PiLaunchUnavailable(RuntimeError):
    pass


class PiLaunchProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    profile_id: str = Field(min_length=1, max_length=256)
    node: str
    sdk_root: str
    agent_dir: str
    workspace: str
    allow_network: bool = False


if not IS_WINDOWS:
    import fcntl

    _DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    _FILE = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
else:
    fcntl = None  # type: ignore[assignment]
    _DIR = 0
    _FILE = 0


def _open_path(path, *, directory):
    if IS_WINDOWS:
        if not path.is_absolute() or ".." in path.parts or path == Path(path.anchor):
            raise PiLaunchUnavailable
        if is_reparse_point(path) or has_reparse_point_ancestor(path):
            raise PiLaunchUnavailable
        try:
            fd = (
                open_dir_nofollow(path)
                if directory
                else open_nofollow(path, os.O_RDONLY, share_for_replace=True)
            )
            info = os.fstat(fd)
            if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                os.close(fd)
                raise PiLaunchUnavailable
            return fd
        except OSError as exc:
            raise PiLaunchUnavailable from exc
    if not path.is_absolute() or ".." in path.parts or path == Path("/"):
        raise PiLaunchUnavailable
    descriptor = os.open("/", _DIR)
    try:
        for index, component in enumerate(path.parts[1:], 1):
            is_directory = directory or index < len(path.parts) - 1
            current = os.open(component, _DIR if is_directory else _FILE, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = current
        info = os.fstat(descriptor)
        if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise PiLaunchUnavailable
        return os.dup(descriptor)
    finally:
        os.close(descriptor)


def _overlaps(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def _require_owner_private(descriptor, *, directory):
    if IS_WINDOWS:
        try:
            verify_owner_only(descriptor, is_dir=directory, label="pi_process")
        except (OSError, SecurityBoundaryError) as exc:
            raise PiLaunchUnavailable from exc
        return
    info = os.fstat(descriptor)
    if (
        info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
    ):
        raise PiLaunchUnavailable


def _require_owner_controlled(descriptor):
    if IS_WINDOWS:
        try:
            if not is_upgradeable_owner_fd(descriptor, is_dir=True):
                raise PiLaunchUnavailable
        except OSError as exc:
            raise PiLaunchUnavailable from exc
        return
    info = os.fstat(descriptor)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PiLaunchUnavailable


def _require_no_alias_files(root):
    # Symlink targets resolve only within the sandbox. Existing hardlinks and
    # special files could bypass the mount boundary, so refuse them before start.
    if IS_WINDOWS:

        def walk_dir(dir_fd: int, depth: int = 0) -> None:
            if depth > 64:
                raise PiLaunchUnavailable
            with scandir_dir(dir_fd) as entries:
                for entry in entries:
                    entry_path = Path(entry.path)
                    if is_reparse_point(entry_path):
                        raise PiLaunchUnavailable
                    st = os.lstat(entry_path)
                    if stat.S_ISDIR(st.st_mode):
                        sub_fd = open_dir_nofollow(entry.name, dir_fd=dir_fd)
                        try:
                            walk_dir(sub_fd, depth + 1)
                        finally:
                            os.close(sub_fd)
                    elif stat.S_ISREG(st.st_mode):
                        fd = open_nofollow(
                            entry.name, os.O_RDONLY, dir_fd=dir_fd, share_for_replace=True
                        )
                        try:
                            if os.fstat(fd).st_nlink != 1:
                                raise PiLaunchUnavailable
                        finally:
                            os.close(fd)
                    else:
                        raise PiLaunchUnavailable

        try:
            walk_dir(root)
        except OSError as exc:
            raise PiLaunchUnavailable from exc
        return

    for _, _, filenames, descriptor in os.fwalk(".", dir_fd=root, follow_symlinks=False):
        for name in filenames:
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PiLaunchUnavailable


def _approved_paths(profile, protected):
    paths = tuple(
        Path(value)
        for value in (profile.node, profile.sdk_root, profile.agent_dir, profile.workspace)
    )
    node, sdk, agent, workspace = paths
    if any(_overlaps(path, root) for path in paths for root in protected):
        raise PiLaunchUnavailable
    if any(
        _overlaps(left, right)
        for left, right in ((agent, workspace), (sdk, workspace), (sdk, agent))
    ):
        raise PiLaunchUnavailable
    return node, sdk, agent, workspace


class _Win32StreamWriter:
    def __init__(self, proc):
        self._proc = proc
        self._buf = bytearray()

    def write(self, data: bytes) -> None:
        self._buf.extend(data)

    async def drain(self) -> None:
        if not self._buf:
            return
        payload = bytes(self._buf)
        self._buf.clear()
        await asyncio.to_thread(self._proc.write_stdin_bytes, payload)

    def close(self) -> None:
        self._proc.close_stdin()


class _Win32StreamReader:
    def __init__(self, proc):
        self._proc = proc
        self._buf = bytearray()

    async def readline(self) -> bytes:
        while True:
            idx = self._buf.find(b"\n")
            if idx >= 0:
                line = bytes(self._buf[: idx + 1])
                del self._buf[: idx + 1]
                return line
            if len(self._buf) > MAX_FRAME_BYTES:
                return bytes(self._buf)
            chunk = await asyncio.to_thread(self._proc.read_stdout_chunk, 65536)
            if not chunk:
                line = bytes(self._buf)
                self._buf.clear()
                return line
            self._buf.extend(chunk)


class _Win32PiAdapter:
    def __init__(self, proc):
        self._proc = proc
        self.stdin = _Win32StreamWriter(proc)
        self.stdout = _Win32StreamReader(proc)

    @property
    def returncode(self):
        return self._proc.returncode

    async def wait(self):
        return await asyncio.to_thread(self._proc.wait, None)

    def kill(self):
        self._proc.terminate_job(1)

    def cleanup(self):
        self._proc.cleanup()


class PiProcess:
    def __init__(self, process, lock_descriptor):
        self.process = process
        self._lock_descriptor = lock_descriptor
        self._retiring = None

    async def close(self, finalize=None):
        if self._retiring is None or (self._retiring.done() and self._lock_descriptor is not None):
            self._retiring = asyncio.create_task(self._close(finalize))
        return await asyncio.shield(self._retiring)

    async def _close(self, finalize):
        process = self.process
        try:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await asyncio.wait_for(process.wait(), 2)
            return process.returncode is not None
        finally:
            if hasattr(process, "cleanup"):
                process.cleanup()
            if process.returncode is not None and self._lock_descriptor is not None:
                try:
                    if finalize is not None:
                        await finalize()
                finally:
                    try:
                        unlock_fd(self._lock_descriptor)
                    except OSError:
                        pass
                    os.close(self._lock_descriptor)
                    self._lock_descriptor = None


async def launch(profile, *, attachment_id, data_dir, protected, expected_session_id):
    node, sdk, agent, workspace = _approved_paths(profile, protected)
    lock = None
    try:
        if IS_WINDOWS:
            from core.platform import win32_sandbox

            with ExitStack() as pins:

                def pinned(path, *, directory):
                    fd = _open_path(path, directory=directory)
                    pins.callback(os.close, fd)
                    return fd

                _ = pinned(node, directory=False)
                sdk_fd, agent_fd, work_fd = (
                    pinned(path, directory=True) for path in (sdk, agent, workspace)
                )
                _ = sdk_fd
                _require_owner_controlled(agent_fd)
                _require_owner_controlled(work_fd)
                for directory in (agent_fd, work_fd):
                    await asyncio.to_thread(_require_no_alias_files, directory)
                _ = pinned(PI_SDK_PEER, directory=False)
                parent = pinned(Path(data_dir), directory=True)
                _require_owner_controlled(parent)

                registry_path = Path(data_dir) / "external-agent"
                ensure_owner_dir(registry_path)
                verify_owner_only(registry_path, is_dir=True, label="pi_registry")

                lock_path = registry_path / f"{attachment_id}.lock"
                lock_created = False
                try:
                    lock = open_nofollow(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                    lock_created = True
                except FileExistsError:
                    lock = open_nofollow(lock_path, os.O_RDWR, 0o600)
                if lock_created:
                    harden_owner_only(lock, is_dir=False)
                _require_owner_private(lock, directory=False)
                lock_fd(lock, exclusive=True, nonblocking=True)

                history_path = registry_path / attachment_id
                ensure_owner_dir(history_path)
                verify_owner_only(history_path, is_dir=True, label="pi_history")
                history_fd = open_dir_nofollow(history_path)
                pins.callback(os.close, history_fd)

                session_path = history_path / "session.jsonl"
                if expected_session_id:
                    session_fd = open_nofollow(session_path, os.O_RDONLY, 0o600)
                    pins.callback(os.close, session_fd)
                else:
                    s_created = False
                    try:
                        session_fd = open_nofollow(
                            session_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600
                        )
                        s_created = True
                    except FileExistsError:
                        session_fd = open_nofollow(session_path, os.O_RDWR, 0o600)
                    pins.callback(os.close, session_fd)
                    if s_created:
                        harden_owner_only(session_fd, is_dir=False)
                _require_owner_private(session_fd, directory=False)
                if expected_session_id and os.fstat(session_fd).st_size == 0:
                    raise PiLaunchUnavailable
                await asyncio.to_thread(_require_no_alias_files, history_fd)

                argv = [
                    str(node),
                    str(PI_SDK_PEER),
                    "--transcript",
                    str(sdk),
                    str(workspace),
                    str(agent),
                    str(history_path),
                    str(session_path),
                ]
                try:
                    win_proc = await asyncio.to_thread(
                        lambda: win32_sandbox.spawn_pi_sandbox(
                            argv,
                            workspace=workspace,
                            sdk_dir=sdk,
                            agent_dir=agent,
                            history_dir=history_path,
                            peer_script=PI_SDK_PEER,
                            allow_network=profile.allow_network,
                            protected_roots=tuple(Path(p) for p in protected),
                        )
                    )
                except win32_sandbox.Win32SandboxError as exc:
                    raise PiLaunchUnavailable from exc
            return PiProcess(_Win32PiAdapter(win_proc), lock)

        with ExitStack() as pins:

            def pinned(path, *, directory):
                fd = _open_path(path, directory=directory)
                pins.callback(os.close, fd)
                return fd

            node_fd = pinned(node, directory=False)
            if not os.fstat(node_fd).st_mode & 0o111:
                raise PiLaunchUnavailable
            sdk_fd, agent_fd, work_fd = (
                pinned(path, directory=True) for path in (sdk, agent, workspace)
            )
            _require_owner_controlled(agent_fd)
            _require_owner_controlled(work_fd)
            for directory in (agent_fd, work_fd):
                await asyncio.to_thread(_require_no_alias_files, directory)
            source = pinned(PI_SDK_PEER, directory=False)
            parent = pinned(Path(data_dir), directory=True)
            _require_owner_controlled(parent)
            try:
                os.mkdir("external-agent", 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            registry = os.open("external-agent", _DIR, dir_fd=parent)
            pins.callback(os.close, registry)
            _require_owner_private(registry, directory=True)
            lock = os.open(
                attachment_id + ".lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=registry,
            )
            _require_owner_private(lock, directory=False)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                os.mkdir(attachment_id, 0o700, dir_fd=registry)
            except FileExistsError:
                pass
            history = os.open(attachment_id, _DIR, dir_fd=registry)
            pins.callback(os.close, history)
            _require_owner_private(history, directory=True)
            flags = _FILE if expected_session_id else _FILE | os.O_CREAT
            session = os.open("session.jsonl", flags, 0o600, dir_fd=history)
            pins.callback(os.close, session)
            _require_owner_private(session, directory=False)
            if expected_session_id and os.fstat(session).st_size == 0:
                raise PiLaunchUnavailable
            # The SDK's supported open() initializes an empty session file
            # before reporting its identity, even before the first prompt.
            await asyncio.to_thread(_require_no_alias_files, history)
            mounts = (
                ("--ro-bind-fd", node_fd, "/node"),
                ("--ro-bind-fd", sdk_fd, "/sdk"),
                ("--ro-bind-fd", source, "/peer.mjs"),
                ("--bind-fd", agent_fd, "/agent"),
                ("--bind-fd", work_fd, "/workspace"),
                ("--bind-fd", history, "/sessions"),
            )
            argv = [
                BWRAP_BIN,
                "--unshare-all",
                "--die-with-parent",
                # Bubblewrap's monitor retains the same flock through sandbox
                # exit even if the Decisions process loses its descriptor.
                "--sync-fd",
                str(lock),
                "--new-session",
                "--ro-bind",
                "/usr",
                "/usr",
                "--ro-bind",
                "/bin",
                "/bin",
                "--ro-bind",
                "/lib",
                "/lib",
                "--ro-bind-try",
                "/lib64",
                "/lib64",
                "--tmpfs",
                "/tmp",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--clearenv",
                "--setenv",
                "PATH",
                "/usr/bin:/bin",
                "--setenv",
                "HOME",
                "/tmp",
            ]
            if profile.allow_network:
                argv += [
                    "--share-net",
                    "--ro-bind",
                    "/etc/resolv.conf",
                    "/etc/resolv.conf",
                    "--ro-bind",
                    "/etc/ssl/certs",
                    "/etc/ssl/certs",
                ]
            for kind, fd, destination in mounts:
                argv += [kind, str(fd), destination]
            argv += [
                "--chdir",
                "/workspace",
                "/node",
                "/peer.mjs",
                "--transcript",
                "/sdk",
                "/workspace",
                "/agent",
                "/sessions",
                "/sessions/session.jsonl",
            ]
            child = await asyncio.create_subprocess_exec(
                *argv,
                pass_fds=(lock, *(fd for _, fd, _ in mounts)),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=MAX_FRAME_BYTES,
                env={},
            )
        return PiProcess(child, lock)
    except BaseException:
        if lock is not None:
            try:
                unlock_fd(lock)
            except OSError:
                pass
            os.close(lock)
        raise

"""Private media authentication custody and original owner-channel ownership.

These objects confer no decoder, provider, task or physical-cleanup authority.
The protected Session owner alone constructs principals and binds connections.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import stat
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import WebSocket

from core.platform.fs import (
    file_identity,
    fsync_dir,
    is_reparse_point,
    open_dir_nofollow,
    open_nofollow,
    pread_fd,
    stat_nofollow,
)
from core.platform.locking import lock_fd
from core.platform.security import harden_owner_only, verify_owner_only
from packages.contracts import media

_HEX = re.compile(r"[0-9a-f]{64}\Z")
_MAX = media.MAX_MEDIA_INTEGER


class MediaSessionError(ValueError):
    def __init__(self, code="unavailable"):
        self.code = (
            code
            if type(code) is str
            and code
            in {
                "bad_packet",
                "denied",
                "unknown_ref",
                "stale",
                "expired",
                "unsupported",
                "bound",
                "capacity",
                "unavailable",
                "conflict",
            }
            else "unavailable"
        )
        super().__init__("Invalid native media operation")


def refuse(code="unavailable"):
    raise MediaSessionError(code)


def private_header(headers, name, *, required=True):
    """Inspect raw header multiplicity before a normalized mapping can hide it."""
    values = [value for key, value in headers.raw if key.lower() == name.lower().encode("ascii")]
    if not values and not required:
        return None
    if len(values) != 1 or len(values[0]) != 64:
        refuse("bad_packet")
    try:
        value = values[0].decode("ascii")
    except UnicodeError:
        refuse("bad_packet")
    if _HEX.fullmatch(value) is None:
        refuse("bad_packet")
    return value


class _KeyDescriptor:
    def __init__(self):
        self.fd = None
        self.closed = False
        self.unknown = False

    def close(self):
        if self.fd is None:
            return self.closed and not self.unknown
        descriptor, self.fd = self.fd, None
        try:
            os.close(descriptor)
        except BaseException:
            self.unknown = True
            raise
        self.closed = True
        return True


class MediaGrantKeyStore:
    """One exclusive original owner of a persistent native32-byte HMAC key."""

    def __init__(self, path: Path, *, workspace: Path, spool_root: Path):
        self._lock = threading.RLock()
        self._owners = []
        self._key = None
        self._unknown = False
        self._closed = False
        self._file = None
        self._parent = None
        self._name = None
        self._directories = []
        self._excluded_roots = ()
        try:
            path = Path(path)
            if not path.is_absolute() or ".." in path.parts or path.name in {"", "."}:
                refuse("bad_packet")
            # These roots are native setup values; never accept an ingress path.
            # Refuse aliases before acquiring or creating any key material.
            self._excluded_roots = tuple(
                self._native_root(root) for root in (workspace, spool_root)
            )
            for root, _ in self._excluded_roots:
                if path == root or root in path.parents:
                    refuse("denied")
            if sys.platform == "win32":
                current = self._open_directory(path.parent)
                verify_owner_only(current.fd, is_dir=True, label=str(path.parent))
            else:
                current = self._open_directory(Path("/"))
                for component in path.parent.parts[1:]:
                    current = self._open_directory(component, current.fd)
                parent = os.fstat(current.fd)
                if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
                    refuse("unavailable")
            excluded = {identity for _, identity in self._excluded_roots}
            if any(identity in excluded for _, _, _, identity in self._directories):
                refuse("denied")
            self._parent, self._name = current, path.name
            owner = _KeyDescriptor()
            self._owners.append(owner)  # Before acquisition, including uncertain opens.
            created = False
            try:
                owner.fd = open_nofollow(
                    path.name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=current.fd
                )
                created = True
            except FileExistsError:
                owner.fd = open_nofollow(
                    path.name, os.O_RDONLY, 0o600, dir_fd=current.fd, share_for_replace=True
                )
            if created:
                harden_owner_only(owner.fd, is_dir=False)
            verify_owner_only(owner.fd, is_dir=False, label=path.name)
            lock_fd(owner.fd, exclusive=True, nonblocking=True)
            info = os.fstat(owner.fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                refuse()
            if sys.platform != "win32" and (
                info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600
            ):
                refuse()
            if created:
                key = secrets.token_bytes(32)
                offset = 0
                while offset < 32:
                    count = os.write(owner.fd, key[offset:])
                    if count <= 0:
                        refuse()
                    offset += count
                os.fsync(owner.fd)
                fsync_dir(current.fd)
            info = os.fstat(owner.fd)
            if info.st_size != 32:
                refuse()
            raw = pread_fd(owner.fd, 33, 0)
            if len(raw) != 32:
                refuse()
            self._file = owner
            self._stamp = self._identity(info)
            self._key = raw
            self.key_sha256 = hashlib.sha256(raw).hexdigest()
            self.key_id = hashlib.sha256(b"kinaiya.media.grant-key.v1\0" + raw).hexdigest()[:32]
            self._check()
        except BaseException as error:
            self._unknown = True
            for owner in reversed(self._owners):
                try:
                    owner.close()
                except BaseException:
                    self._unknown = True
            self._key = None
            if not isinstance(error, Exception):
                raise
            raise MediaSessionError() from None

    @staticmethod
    def _identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    @staticmethod
    def _native_root(value):
        root = Path(value)
        if not root.is_absolute() or ".." in root.parts or is_reparse_point(root):
            refuse("bad_packet")
        if root.resolve(strict=True) != root:
            refuse()
        fd = open_dir_nofollow(root)
        try:
            info = os.fstat(fd)
            if not stat.S_ISDIR(info.st_mode):
                refuse()
            return root, file_identity(fd)
        finally:
            os.close(fd)

    def _open_directory(self, name, parent=None):
        owner = _KeyDescriptor()
        self._owners.append(owner)
        owner.fd = open_dir_nofollow(name, dir_fd=parent)
        info = os.fstat(owner.fd)
        if sys.platform != "win32":
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()}:
                refuse()
            if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
                refuse()
        elif not stat.S_ISDIR(info.st_mode):
            refuse()
        self._directories.append((owner, parent, name, file_identity(owner.fd)))
        return owner

    def _check(self):
        if self._closed or self._unknown or self._key is None or self._file.fd is None:
            refuse()
        for root, identity in self._excluded_roots:
            if self._native_root(root) != (root, identity):
                self._unknown = True
                refuse()
        for owner, parent, name, identity in self._directories:
            held = os.fstat(owner.fd)
            linked = stat_nofollow(name, dir_fd=parent)
            if not stat.S_ISDIR(linked.st_mode) or file_identity(owner.fd) != identity:
                self._unknown = True
                refuse()
            if sys.platform != "win32":
                if (
                    (linked.st_dev, linked.st_ino) != identity
                    or held.st_uid not in {0, os.geteuid()}
                    or held.st_mode & 0o022
                    and not (held.st_uid == 0 and held.st_mode & stat.S_ISVTX)
                ):
                    self._unknown = True
                    refuse()
            if identity in {pinned for _, pinned in self._excluded_roots}:
                self._unknown = True
                refuse("denied")
        try:
            verify_owner_only(self._parent.fd, is_dir=True, label="media key parent")
            verify_owner_only(self._file.fd, is_dir=False, label="media key")
        except PermissionError:
            self._unknown = True
            refuse()
        info = os.fstat(self._file.fd)
        current = stat_nofollow(self._name, dir_fd=self._parent.fd)
        if (
            self._identity(info) != self._stamp
            or self._identity(current) != self._stamp
            or info.st_nlink != 1
        ):
            self._unknown = True
            refuse()

    def authenticate_digest(self, domain: bytes, body: bytes) -> str:
        if type(domain) is not bytes or type(body) is not bytes or len(body) > 65_536:
            refuse("bound")
        with self._lock:
            try:
                self._check()
            except BaseException as error:
                self._unknown = True
                if not isinstance(error, Exception):
                    raise
                raise MediaSessionError() from None
            return hmac.new(self._key, domain + body, hashlib.sha256).hexdigest()

    def close(self) -> bool:
        with self._lock:
            if self._closed:
                return not self._unknown
            positive = True
            for owner in reversed(self._owners):
                try:
                    positive = owner.close() and positive
                except BaseException as error:
                    self._unknown = True
                    positive = False
                    if not isinstance(error, Exception):
                        raise
            self._key = None
            self._closed = positive
            return positive and not self._unknown


@dataclass(frozen=True, slots=True, repr=False)
class NativeMediaPrincipal:
    issuer: object
    auth_identity: object
    auth_generation: int
    app_instance: str
    role: str
    client_capability: str | None = field(repr=False)


@dataclass(slots=True, eq=False, repr=False)
class MediaConnection:
    instance: str
    ws: WebSocket
    principal: NativeMediaPrincipal
    source: object
    after: int
    source_id: str | None = None
    client_instance: str | None = None
    session_id: str | None = None
    receiver: asyncio.Task | None = None
    sender: asyncio.Task | None = None
    fence_job: asyncio.Task | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    fenced: bool = False
    unknown: bool = False
    joined: bool = False
    disconnected: bool = False
    retirement_task: asyncio.Task | None = None
    workers_assigned: asyncio.Event = field(default_factory=asyncio.Event)
    starting_worker: object | None = None


class MediaOwnerEventHub:
    """Own the original media-mode sender and exactly ONE retained receiver."""

    def __init__(self, owner):
        self._owner = owner
        self._connections = {}
        self._closed = False

    async def serve_authenticated(self, ws, hello):
        connection = None
        try:
            if (
                self._closed
                or type(hello) is not dict
                or set(hello) - {"token", "after", "session_id", "media"}
            ):
                refuse("bad_packet")
            private = hello.get("media")
            if type(private) is not dict or set(private) != {"v", "source", "client_capability"}:
                refuse("bad_packet")
            if type(private["v"]) is not int or private["v"] != 1:
                refuse("bad_packet")
            capability = private["client_capability"]
            if type(capability) is not str or _HEX.fullmatch(capability) is None:
                refuse("bad_packet")
            after = hello.get("after", 0)
            if type(after) is not int or not 0 <= after <= _MAX:
                refuse("bad_packet")
            token, session_id = hello.get("token"), hello.get("session_id")
            if (
                type(token) is not str
                or len(token) > 4096
                or type(session_id) is not str
                or not 0 < len(session_id) <= 128
                or len(session_id.encode("utf-8", "strict")) > 128
            ):
                refuse("bad_packet")
            source_fields = private["source"]
            if type(source_fields) is not dict or set(source_fields) != {
                "backend_id",
                "receipt_id",
                "sha256",
            }:
                refuse("bad_packet")
            if any(
                type(source_fields[name]) is not str or len(source_fields[name]) != size
                for name, size in (("backend_id", 32), ("receipt_id", 32), ("sha256", 64))
            ):
                refuse("bad_packet")
            source = media.MediaNativeRef.model_validate(private["source"], strict=True)
            principal = self._owner.authenticate_websocket(ws, token, capability)
            if len(self._connections) >= 16:
                refuse("capacity")
            connection = MediaConnection(secrets.token_hex(16), ws, principal, source, after)
            self._connections[connection.instance] = connection
            # A retained registry member exists before association or task scheduling.
            try:
                ack = await self._owner.run_native(
                    self._owner.associate_connection, connection, hello.get("session_id")
                )
                if connection.fenced or self._closed:
                    self.fence(connection.instance, "disconnect")
                    return
                connection.starting_worker = self._receive(connection)
                connection.receiver = asyncio.create_task(connection.starting_worker)
                connection.starting_worker = None
                if connection.fenced:
                    return
                connection.starting_worker = self._send(connection, ack)
                connection.sender = asyncio.create_task(connection.starting_worker)
                connection.starting_worker = None
            except BaseException:
                if connection.starting_worker is not None:
                    # Task creation may not have returned its original handle.
                    # Retain that coroutine/candidate and never claim closure.
                    connection.unknown = True
                raise
            finally:
                connection.workers_assigned.set()
            done, _ = await asyncio.wait(
                {connection.receiver, connection.sender}, return_when=asyncio.FIRST_COMPLETED
            )
            for original in done:
                original.result()
        except BaseException as error:
            if connection is not None:
                connection.unknown = connection.unknown or not isinstance(error, Exception)
                self.fence(connection.instance, "disconnect")
            if not isinstance(error, Exception):
                raise
        finally:
            if connection is not None:
                connection.workers_assigned.set()
                self.fence(connection.instance, "disconnect")
                await asyncio.shield(self.retire(connection.instance))
            else:
                try:
                    await ws.close(code=1008)
                except Exception:
                    pass

    async def _receive(self, connection):
        ws = connection.ws
        try:
            while not connection.fenced:
                remaining = self._owner.connection_remaining(connection)
                try:
                    event = await asyncio.wait_for(ws.receive(), timeout=min(remaining, 1.0))
                except TimeoutError:
                    continue
                if event.get("type") == "websocket.disconnect":
                    connection.disconnected = True
                    return
                # No post-hello media WS command grammar has been selected.
                refuse("bad_packet")
        finally:
            self.fence(connection.instance, "disconnect")

    async def _send(self, connection, ack):
        ws = connection.ws
        if connection.fenced:
            return
        self._owner.connection_remaining(connection)
        await ws.send_json(ack)
        if connection.fenced:
            return
        connection.started.set()
        while not connection.fenced:
            self._owner.connection_remaining(connection)
            entries = await self._owner.run_native(
                self._owner.store.read,
                after=connection.after,
                limit=100,
                session_id=connection.session_id,
            )
            for event in entries:
                self._owner.connection_remaining(connection)
                await ws.send_json(event.model_dump(mode="json"))
                connection.after = event.sequence
            if not entries:
                await asyncio.sleep(0.1)

    def fence(self, connection_instance, reason):
        connection = self._connections.get(connection_instance)
        if connection is None:
            return
        connection.fenced = True
        bound = self._owner.fence_connection_memory(connection, reason)
        if bound and connection.fence_job is None:
            connection.fence_job = asyncio.create_task(
                self._owner.run_native(self._owner.fence_connection_locked, connection, reason)
            )

    async def retire(self, connection_instance):
        connection = self._connections.get(connection_instance)
        if connection is None:
            return False
        if connection.retirement_task is None:
            connection.retirement_task = asyncio.create_task(self._retire_original(connection))
        return await asyncio.shield(connection.retirement_task)

    async def _retire_original(self, connection):
        connection_instance = connection.instance
        ws = connection.ws
        self.fence(connection_instance, "disconnect")
        # Association may still be assigning its original native workers.
        # A deadline/cancelled waiter cannot retire an absent future sender.
        await connection.workers_assigned.wait()
        self.fence(connection_instance, "disconnect")
        tasks = {
            task
            for task in (connection.receiver, connection.sender)
            if task is not None and task is not asyncio.current_task()
        }
        # Fenced loops exit cooperatively after their actual current I/O.
        # A resistant sender/receiver remains owned; no parallel close can
        # interrupt it and be mistaken for a positive join.
        if tasks:
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            if any(task.cancelled() for task in tasks) or any(
                isinstance(result, BaseException) and not isinstance(result, Exception)
                for result in outcomes
            ):
                # Retirement may finish before the serving observer sees the
                # same cancelled worker. Its absence is not a positive join.
                connection.unknown = True
        if connection.unknown or connection.starting_worker is not None:
            return False
        try:
            await ws.close(code=1008)
        except BaseException:
            connection.unknown = True
        if connection.fence_job is not None:
            try:
                await asyncio.shield(connection.fence_job)
            except BaseException:
                connection.unknown = True
                return False
        if connection.unknown:
            return False
        connection.joined = True
        await self._owner.run_native(self._owner.retire_connection_locked, connection)
        self._connections.pop(connection.instance, None)
        return True

    async def close(self):
        self._closed = True
        originals = tuple(self._connections)
        for instance in originals:
            self.fence(instance, "disconnect")
        results = await asyncio.gather(
            *(self.retire(instance) for instance in originals), return_exceptions=True
        )
        return all(result is True for result in results)

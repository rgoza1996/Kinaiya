"""Observer-only native identity and nested-process release evidence.

Only WorkerManager signals processes. These separately retained pidfds (or
Win32 hProcess handles) prove that the originally observed native peer was
extinguished; an empty outer process group alone does not establish that fact.
"""

import asyncio
import errno
import hashlib
import os
import socket
import stat
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path

from packages.resources.processes import _adopt_member, _pidfd_pid, _proc_stat_full

IS_WINDOWS = sys.platform == "win32"
if not IS_WINDOWS:
    import fcntl

    _SEALS = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
else:
    _SEALS = 0

MAX_OBSERVERS = 16
MAX_ANCESTORS = 8
MAX_EXECUTABLE_BYTES = 64 * 1024**2


def _need(value, message):
    if not value:
        raise ValueError(message)


def _namespaces(pid):
    nspid = None
    # No environment, command line, credentials, serials or diagnostic tails.
    with open(f"/proc/{pid}/status", "rb") as source:
        raw = source.read(64 * 1024 + 1)
    _need(len(raw) <= 64 * 1024, "Native status exceeds its bound")
    for line in raw.splitlines():
        if line.startswith(b"NSpid:"):
            nspid = tuple(int(item) for item in line.split()[1:])
    _need(nspid and nspid[0] == pid, "Native namespace PID is unavailable")
    spaces = tuple(os.readlink(f"/proc/{pid}/ns/{kind}") for kind in ("pid", "net"))
    return nspid, spaces


def _verify_readonly_bound_executable(pid, fd, before):
    """Accept bwrap --ro-bind-data executable only when unlinked, 0500, and ST_RDONLY."""
    _need(
        before.st_uid == os.geteuid()
        and before.st_nlink == 0
        and stat.S_IMODE(before.st_mode) == 0o500
        and bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY),
        "Native executable is not an immutable sealed input",
    )
    try:
        guest_fd = os.open(
            f"/proc/{pid}/root/runtime/llama-server",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError as exc:
        raise ValueError("Native executable is not an immutable sealed input") from exc
    try:
        guest = os.fstat(guest_fd)
        _need(
            stat.S_ISREG(guest.st_mode)
            and guest.st_uid == os.geteuid()
            and guest.st_nlink == 0
            and stat.S_IMODE(guest.st_mode) == 0o500
            and (guest.st_dev, guest.st_ino, guest.st_size)
            == (before.st_dev, before.st_ino, before.st_size)
            and bool(os.fstatvfs(guest_fd).f_flag & os.ST_RDONLY),
            "Native executable is not an immutable sealed input",
        )
    finally:
        os.close(guest_fd)


def _sealed_executable(pid, pin):
    """Open the observed process's executable, not a mutable owner pathname."""
    _need(
        type(pin["bytes"]) is int and 0 < pin["bytes"] <= MAX_EXECUTABLE_BYTES,
        "Native executable exceeds its verification bound",
    )
    # /proc/PID/exe is intentionally a kernel magic link. Caller brackets this
    # open/hash with a retained pidfd and stable kernel start/ancestry checks.
    fd = os.open(f"/proc/{pid}/exe", os.O_RDONLY | os.O_CLOEXEC)
    try:
        before = os.fstat(fd)
        _need(
            stat.S_ISREG(before.st_mode) and before.st_size == pin["bytes"],
            "Native executable size/type changed",
        )
        try:
            seals = fcntl.fcntl(fd, fcntl.F_GET_SEALS)
        except OSError as exc:
            _need(
                exc.errno == errno.EINVAL,
                "Native executable is not an immutable sealed input",
            )
            _verify_readonly_bound_executable(pid, fd, before)
        else:
            if seals & _SEALS != _SEALS:
                _need(
                    seals == fcntl.F_SEAL_SEAL,
                    "Native executable is not an immutable sealed input",
                )
                _verify_readonly_bound_executable(pid, fd, before)
        digest, count = hashlib.sha256(), 0
        while chunk := os.read(fd, 1024 * 1024):
            count += len(chunk)
            _need(count <= pin["bytes"], "Native executable changed while hashing")
            digest.update(chunk)
        _need(
            count == pin["bytes"] and digest.hexdigest() == pin["sha256"],
            "Native executable digest changed",
        )
        after = os.fstat(fd)
        _need(
            (before.st_dev, before.st_ino, before.st_size)
            == (after.st_dev, after.st_ino, after.st_size),
            "Native executable changed",
        )
        return before.st_dev, before.st_ino
    finally:
        os.close(fd)


@dataclass(eq=False)
class NativeLease:
    outer_pid: int
    start_time: int
    executable_pin: dict
    socket_path: Path
    handles: dict = field(default_factory=dict)
    observations: dict = field(default_factory=dict)
    native_pid: int | None = None
    init_pid: int | None = None
    executable_inode: tuple | None = None
    socket_inode: tuple | None = None
    identity: object = None
    released: bool = False

    def leader_current(self):
        if IS_WINDOWS:
            from packages.resources._win32_job import open_process_handle, verify_process_handle

            if self.outer_pid not in self.handles:
                h = open_process_handle(self.outer_pid)
                if not h:
                    return False
                if (
                    verify_process_handle(
                        h, expected_pid=self.outer_pid, expected_creation_time=self.start_time
                    )
                    is None
                ):
                    from packages.resources._win32_job import close_handle

                    close_handle(h)
                    return False
                self.handles[self.outer_pid] = h
            return (
                verify_process_handle(
                    self.handles[self.outer_pid],
                    expected_pid=self.outer_pid,
                    expected_creation_time=self.start_time,
                )
                is not None
            )
        before = _proc_stat_full(self.outer_pid)
        return bool(
            before is not None
            and before[0] not in {"Z", "X", "x"}
            and before[2] == before[3] == self.outer_pid
            and before[4] == self.start_time
            and (
                self.outer_pid not in self.handles
                or _pidfd_pid(self.handles[self.outer_pid]) == self.outer_pid
            )
        )

    def observe(self, pid):
        _need(not self.released and self.leader_current(), "Native outer owner changed")
        if IS_WINDOWS:
            from packages.resources._win32_job import open_process_handle, verify_process_handle

            if pid not in self.handles:
                _need(len(self.handles) < MAX_OBSERVERS, "Native observer bound exceeded")
                h = open_process_handle(pid)
                _need(h is not None, "Native observer identity is unavailable")
                self.handles[pid] = h
            info = verify_process_handle(self.handles[pid], expected_pid=pid)
            _need(info is not None, "Native observer binding changed")
            _, ctime, exe_path = info
            prev = self.observations.get(pid)
            obs = (ctime, exe_path)
            _need(prev is None or prev == obs, "Native process identity changed")
            self.observations[pid] = obs
            self.init_pid = self.outer_pid
            _need(self.leader_current(), "Native outer owner changed during observation")
            return [pid] if pid == self.outer_pid else [pid, self.outer_pid]
        chain = []
        for _ in range(MAX_ANCESTORS):
            before = _proc_stat_full(pid)
            _need(
                before is not None
                and before[0] not in {"Z", "X", "x"}
                and before[2] == before[3] == self.outer_pid,
                "Native ancestry is outside its owned group/session",
            )
            if pid not in self.handles:
                _need(len(self.handles) < MAX_OBSERVERS, "Native observer bound exceeded")
                fd = _adopt_member(self.outer_pid, pid)
                _need(fd is not None, "Native observer identity is unavailable")
                # Retain even if a later check fails. Unknown is not extinction.
                self.handles[pid] = fd
            _need(_pidfd_pid(self.handles[pid]) == pid, "Native observer binding changed")
            nspid, spaces = _namespaces(pid)
            after = _proc_stat_full(pid)
            _need(
                after is not None
                and before[1:] == after[1:]
                and after[0] not in {"Z", "X", "x"}
                and _pidfd_pid(self.handles[pid]) == pid,
                "Native ancestry changed during observation",
            )
            previous = self.observations.get(pid)
            observation = (after[4], nspid, spaces)
            _need(
                previous is None
                or previous == observation
                or (
                    pid == self.outer_pid
                    and self.native_pid is None
                    and previous[0] == observation[0]
                ),
                "Native namespace identity changed",
            )
            self.observations[pid] = observation
            chain.append(pid)
            if len(nspid) > 1 and nspid[-1] == 1:
                _need(self.init_pid in {None, pid}, "Native namespace init changed")
                self.init_pid = pid
            if pid == self.outer_pid:
                _need(self.leader_current(), "Native outer owner changed during observation")
                return chain
            pid = before[1]
        raise ValueError("Native ancestry exceeds its depth bound")

    def check_socket(self):
        if IS_WINDOWS:
            import ctypes
            from ctypes import wintypes

            from core.platform.fs import has_reparse_point_ancestor
            from core.platform.security import (
                _sid_equal,
                _well_known_sid_bytes,
                current_user_sid,
            )

            _need(
                not has_reparse_point_ancestor(self.socket_path.parent),
                "Native socket parent contains a reparse point",
            )
            row = self.socket_path.lstat()
            attrs = getattr(row, "st_file_attributes", 0)
            _need(
                not (attrs & 0x0010) and bool(attrs & 0x0400),
                "Native socket is not a Windows AF_UNIX socket",
            )

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            adv = ctypes.WinDLL("advapi32", use_last_error=True)
            k32.CreateFileW.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            k32.CreateFileW.restype = wintypes.HANDLE
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.LocalFree.argtypes = [ctypes.c_void_p]
            k32.LocalFree.restype = ctypes.c_void_p
            k32.GetFileInformationByHandleEx.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            k32.GetFileInformationByHandleEx.restype = wintypes.BOOL
            adv.GetSecurityInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                wintypes.DWORD,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            adv.GetSecurityInfo.restype = wintypes.DWORD

            class _TAG_INFO(ctypes.Structure):
                _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

            class _ACL_SIZE_INFO(ctypes.Structure):
                _fields_ = [
                    ("AceCount", wintypes.DWORD),
                    ("AclBytesInUse", wintypes.DWORD),
                    ("AclBytesFree", wintypes.DWORD),
                ]

            class _ACE_HEADER(ctypes.Structure):
                _fields_ = [
                    ("AceType", wintypes.BYTE),
                    ("AceFlags", wintypes.BYTE),
                    ("AceSize", wintypes.WORD),
                ]

            adv.GetAclInformation.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.c_int,
            ]
            adv.GetAclInformation.restype = wintypes.BOOL
            adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
            adv.GetAce.restype = wintypes.BOOL
            adv.ConvertStringSidToSidW.argtypes = [
                wintypes.LPCWSTR,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            adv.ConvertStringSidToSidW.restype = wintypes.BOOL

            invalid = ctypes.c_void_p(-1).value
            h = k32.CreateFileW(
                str(self.socket_path),
                0x00020000 | 0x0080,  # READ_CONTROL | FILE_READ_ATTRIBUTES
                0x00000007,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
                None,
                3,  # OPEN_EXISTING
                0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
                None,
            )
            _need(h is not None and h != invalid, "Native socket handle is unavailable")
            sd = ctypes.c_void_p()
            try:
                tag_info = _TAG_INFO()
                ok = k32.GetFileInformationByHandleEx(
                    wintypes.HANDLE(h), 9, ctypes.byref(tag_info), ctypes.sizeof(tag_info)
                )
                _need(
                    bool(ok)
                    and not (tag_info.FileAttributes & 0x0010)
                    and bool(tag_info.FileAttributes & 0x0400)
                    and tag_info.ReparseTag == 0x80000023,
                    "Native socket is not a Windows AF_UNIX socket",
                )
                owner_sid = ctypes.c_void_p()
                dacl = ctypes.c_void_p()
                rc = adv.GetSecurityInfo(
                    wintypes.HANDLE(h),
                    1,
                    0x00000005,  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
                    ctypes.byref(owner_sid),
                    None,
                    ctypes.byref(dacl),
                    None,
                    ctypes.byref(sd),
                )
                _need(
                    rc == 0 and bool(owner_sid.value) and _sid_equal(owner_sid, current_user_sid()),
                    "Native socket is not owned by the current user",
                )
                _need(bool(dacl.value), "Native socket has a NULL DACL")
                sz = _ACL_SIZE_INFO()
                _need(
                    bool(adv.GetAclInformation(dacl, ctypes.byref(sz), ctypes.sizeof(sz), 2)),
                    "Native socket ACL inspection failed",
                )
                forbidden = ("S-1-1-0", "S-1-5-32-545", "S-1-5-11", "S-1-15-2-1", "S-1-15-2-2")
                bad_sids = [_well_known_sid_bytes(sddl) for sddl in forbidden]
                for idx in range(sz.AceCount):
                    ace = ctypes.c_void_p()
                    _need(
                        bool(adv.GetAce(dacl, idx, ctypes.byref(ace))),
                        "Native socket ACE read failed",
                    )
                    hdr = ctypes.cast(ace, ctypes.POINTER(_ACE_HEADER)).contents
                    if hdr.AceType != 0:  # ignore deny ACEs; check allow ACEs
                        continue
                    ace_sid = ctypes.c_void_p(ace.value + 8)
                    for bsid in bad_sids:
                        _need(
                            not _sid_equal(ace_sid, bsid),
                            "Native socket grants access to an untrusted principal",
                        )
            finally:
                if sd.value:
                    k32.LocalFree(sd)
                k32.CloseHandle(wintypes.HANDLE(h))

            inode = row.st_dev, row.st_ino
            _need(self.socket_inode in {None, inode}, "Native socket incarnation changed")
            return inode
        row = self.socket_path.lstat()
        _need(
            stat.S_ISSOCK(row.st_mode) and row.st_uid == os.geteuid() and not row.st_mode & 0o077,
            "Native socket is not private",
        )
        inode = row.st_dev, row.st_ino
        _need(self.socket_inode in {None, inode}, "Native socket incarnation changed")
        return inode

    def _native_executable(self, pid, *, socket_inode=None):
        """Check a process without treating it as an HTTP peer or ready worker."""
        _need(self.native_pid in {None, pid}, "Native peer incarnation changed")
        _need(pid != self.outer_pid, "Native process is the outer owner")
        chain = self.observe(pid)
        if IS_WINDOWS:
            from packages.resources._win32_job import (
                verify_executable_sha256,
                verify_process_handle,
            )

            info = verify_process_handle(self.handles[pid], expected_pid=pid)
            _need(info is not None, "Native process handle invalid")
            _, _, exe_path = info
            inode = verify_executable_sha256(
                exe_path, self.executable_pin["bytes"], self.executable_pin["sha256"]
            )
            if self.executable_inode is not None:
                _need(inode == self.executable_inode, "Native executable incarnation changed")
            _need(
                self.observe(pid) == chain
                and (socket_inode is None or self.check_socket() == socket_inode),
                "Native process changed during verification",
            )
            return inode
        _need(
            self.init_pid is not None and self.init_pid != pid and self.init_pid in chain,
            "Native peer has no observed namespace init",
        )
        peer_spaces = self.observations[pid][2]
        _need(peer_spaces == self.observations[self.init_pid][2], "Native/init namespaces differ")
        host_spaces = tuple(os.readlink(f"/proc/self/ns/{kind}") for kind in ("pid", "net"))
        _need(
            all(native != host for native, host in zip(peer_spaces, host_spaces, strict=True)),
            "Native peer is not isolated from host PID/network namespaces",
        )
        row = os.stat(f"/proc/{pid}/exe")
        _need(
            type(self.executable_pin["bytes"]) is int
            and 0 < self.executable_pin["bytes"] <= MAX_EXECUTABLE_BYTES
            and stat.S_ISREG(row.st_mode)
            and row.st_size == self.executable_pin["bytes"],
            "Native executable size/type changed",
        )
        if self.executable_inode is None:
            inode = _sealed_executable(pid, self.executable_pin)
        else:
            inode = row.st_dev, row.st_ino
            _need(inode == self.executable_inode, "Native executable incarnation changed")
        # Recheck exact process and ancestry after hashing before binding it.
        _need(
            self.observe(pid) == chain
            and (socket_inode is None or self.check_socket() == socket_inode),
            "Native process changed during verification",
        )
        current_exe = os.stat(f"/proc/{pid}/exe")
        _need(
            (current_exe.st_dev, current_exe.st_ino) == inode,
            "Native executable changed during verification",
        )
        return inode

    def observe_native(self, pid):
        """Retain a sealed native/init identity even before its listener exists.

        This observer grants no HTTP readiness or socket-unlink authority.
        """
        inode = self._native_executable(pid)
        self.native_pid, self.executable_inode = pid, inode

    def verify_peer(self, peer):
        before_inode = self.check_socket()
        if IS_WINDOWS:
            pid = peer.peer_pid()
        else:
            pid, uid, _ = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            _need(uid == os.geteuid(), "Native peer UID changed")
        inode = self._native_executable(pid, socket_inode=before_inode)
        self.native_pid, self.executable_inode, self.socket_inode = pid, inode, before_inode

    def bind(self, identity):
        _need(
            identity.worker_id == "gguf"
            and identity.pid == self.outer_pid
            and identity.start_time == self.start_time
            and self.native_pid is not None
            and self.init_pid is not None
            and self.socket_inode is not None
            and self.identity in {None, identity},
            "Native ready worker identity differs",
        )
        self.identity = identity
        self.current(identity)
        return self

    def current(self, identity):
        _need(
            not self.released and self.identity is identity and self.leader_current(),
            "Native lease is not current",
        )
        _need(self.socket_inode == self.check_socket(), "Native ready socket changed")
        if IS_WINDOWS:
            from packages.resources._win32_job import verify_process_handle

            for pid in (self.outer_pid, self.native_pid, self.init_pid):
                _need(
                    pid in self.handles
                    and verify_process_handle(self.handles[pid], expected_pid=pid) is not None,
                    "Native ready process identity changed",
                )
            return
        for pid in (self.outer_pid, self.native_pid, self.init_pid):
            _need(
                pid in self.handles and _pidfd_pid(self.handles[pid]) == pid,
                "Native ready process identity changed",
            )

    async def extinct(self, *, timeout_s=5):
        _need(
            self.native_pid is not None and self.init_pid is not None,
            "Native/init identities were never established",
        )
        end = asyncio.get_running_loop().time() + timeout_s
        while True:
            if IS_WINDOWS:
                from packages.resources._win32_job import wait_process_handle

                if self.handles and all(
                    wait_process_handle(h, 0) is not None for h in self.handles.values()
                ):
                    return True
            else:
                if self.handles and all(_pidfd_pid(fd) == -1 for fd in self.handles.values()):
                    return True
            if asyncio.get_running_loop().time() >= end:
                return False
            await asyncio.sleep(0.01)

    def forget(self):
        if IS_WINDOWS:
            from packages.resources._win32_job import close_handle, wait_process_handle

            _need(
                self.handles
                and all(wait_process_handle(h, 0) is not None for h in self.handles.values()),
                "Cannot forget an unconfirmed native process",
            )
            try:
                inode = self.check_socket()
            except FileNotFoundError:
                pass
            else:
                _need(
                    self.socket_inode is not None and inode == self.socket_inode,
                    "Cannot remove an unbound native socket",
                )
                self.socket_path.unlink()
            for h in self.handles.values():
                close_handle(h)
            self.handles.clear()
            self.released = True
            return
        _need(
            self.handles and all(_pidfd_pid(fd) == -1 for fd in self.handles.values()),
            "Cannot forget an unconfirmed native process",
        )
        try:
            inode = self.check_socket()
        except FileNotFoundError:
            pass
        else:
            _need(
                self.socket_inode is not None and inode == self.socket_inode,
                "Cannot remove an unbound native socket",
            )
            self.socket_path.unlink()
        for fd in self.handles.values():
            os.close(fd)
        self.handles.clear()
        self.released = True

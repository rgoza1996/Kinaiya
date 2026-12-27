"""Trusted media hold-before-exec helper, without lifecycle authority.

The native owner supplies grant/config/control/read-only source descriptors.
On Linux, only the control and source survive as FD3/FD4 after the exact grant
and all checks. On Windows, inherited anonymous pipe handles and a read-only
source handle are passed via ``--win32-handles`` and forwarded via explicit
``--control-in-handle``, ``--control-out-handle``, ``--source-handle`` flags.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import socket
import stat
import sys

IS_WINDOWS = sys.platform == "win32"
if not IS_WINDOWS:
    import fcntl

    _SEALS = fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE
else:
    _SEALS = 0

if __package__:
    from ._bootstrap_protocol import BOOTSTRAP_ENTRY, BOOTSTRAP_ENTRY_FLAG
else:
    from _bootstrap_protocol import BOOTSTRAP_ENTRY, BOOTSTRAP_ENTRY_FLAG

MAX_CONFIG_BYTES = 65_536
_FD = re.compile(r"[1-9][0-9]{0,9}\Z")
_FD_MAX = (1 << (ctypes.sizeof(ctypes.c_int) * 8 - 1)) - 1
_NONCE = re.compile(r"[0-9a-f]{32}\Z")
_CONFIG_KEYS = frozenset({"nonce", "parent_pid", "argv", "cwd", "env"})


def _descriptor(value: str) -> int:
    if _FD.fullmatch(value) is None:
        raise ValueError
    fd = int(value)
    if not 2 < fd <= _FD_MAX:
        raise ValueError
    return fd


def _handle(value: str) -> int:
    if _FD.fullmatch(value) is None:
        raise ValueError
    handle = int(value)
    if handle <= 0:
        raise ValueError
    return handle


def _read_only(fd: int) -> bool:
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    return flags & os.O_ACCMODE == os.O_RDONLY and not flags & os.O_PATH


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_number(_: str) -> None:
    raise ValueError


def _config_from_bytes(raw: bytes, nonce: str, parent: int):
    cfg = json.loads(
        raw.decode("utf-8", "strict"),
        object_pairs_hook=_pairs,
        parse_constant=_reject_number,
        parse_float=_reject_number,
    )
    if type(cfg) is not dict or cfg.keys() != _CONFIG_KEYS:
        raise ValueError
    if type(cfg["nonce"]) is not str or cfg["nonce"] != nonce:
        raise ValueError
    if type(cfg["parent_pid"]) is not int or cfg["parent_pid"] <= 0:
        raise ValueError
    if cfg["parent_pid"] != parent or os.getppid() != parent:
        raise ValueError
    if type(cfg["argv"]) is not list or type(cfg["env"]) is not dict:
        raise ValueError
    for value in (cfg["cwd"], *cfg["argv"], *cfg["env"].keys(), *cfg["env"].values()):
        if type(value) is not str:
            raise ValueError
        value.encode("utf-8", "strict")
    if __package__:
        from ._bootstrap import _valid_cfg
    else:
        from _bootstrap import _valid_cfg

    validated = _valid_cfg(cfg, nonce)
    if validated is None:
        raise ValueError
    return validated


def _config(fd: int, size: int, nonce: str, parent: int):
    if os.lseek(fd, 0, os.SEEK_SET) != 0:
        raise ValueError
    parts, total = [], 0
    while total < size:
        chunk = os.read(fd, min(MAX_CONFIG_BYTES, size - total))
        if not chunk:
            raise ValueError
        total += len(chunk)
        if total > size or total > MAX_CONFIG_BYTES:
            raise ValueError
        parts.append(chunk)
    if os.read(fd, 1) != b"":
        raise ValueError
    return _config_from_bytes(b"".join(parts), nonce, parent)


def _control(fd: int) -> None:
    control = socket.socket(fileno=fd)
    try:
        if (
            control.family != socket.AF_UNIX
            or control.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
        ):
            raise ValueError
        control.getpeername()
    finally:
        # Inspection borrows the exact original, never a second close owner.
        control.detach()


def _enrollment_fd(value: str) -> int:
    return _descriptor(value)


def _validate_enrollment(fd: int) -> None:
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    if flags & os.O_ACCMODE != os.O_WRONLY or flags & getattr(os, "O_PATH", 0):
        raise ValueError
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise ValueError
    link = os.readlink(f"/proc/self/fd/{fd}")
    if not link.endswith("/cgroup.procs"):
        raise ValueError

    class _Statfs(ctypes.Structure):
        _fields_ = [("f_type", ctypes.c_long), ("_pad", ctypes.c_char * 512)]

    buffer = _Statfs()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.fstatfs(fd, ctypes.byref(buffer)) != 0 or buffer.f_type != 0x63677270:
        raise ValueError


def _run_win32() -> int:
    import msvcrt
    from ctypes import wintypes

    args = sys.argv
    report_entry = len(args) == 9 and args[-1] == BOOTSTRAP_ENTRY_FLAG
    if report_entry:
        args = args[:-1]
    if len(args) != 8 or args[1] != "--win32-handles":
        raise ValueError
    _, _, grant_s, config_s, nonce, ctrl_in_s, ctrl_out_s, source_s = args
    grant_h, config_h, ctrl_in_h, ctrl_out_h, source_h = (
        _handle(v) for v in (grant_s, config_s, ctrl_in_s, ctrl_out_s, source_s)
    )
    originals = (grant_h, config_h, ctrl_in_h, ctrl_out_h, source_h)
    if len(set(originals)) != 5 or _NONCE.fullmatch(nonce) is None:
        raise ValueError

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFileType.argtypes = [wintypes.HANDLE]
    k32.GetFileType.restype = wintypes.DWORD
    for h in (grant_h, config_h, ctrl_in_h, ctrl_out_h):
        if k32.GetFileType(wintypes.HANDLE(h)) != 3:  # FILE_TYPE_PIPE
            raise ValueError
    if k32.GetFileType(wintypes.HANDLE(source_h)) != 1:  # FILE_TYPE_DISK
        raise ValueError

    class _TAG_INFO(ctypes.Structure):
        _fields_ = [("FileAttributes", wintypes.DWORD), ("ReparseTag", wintypes.DWORD)]

    k32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    tag = _TAG_INFO()
    if not k32.GetFileInformationByHandleEx(
        wintypes.HANDLE(source_h), 9, ctypes.byref(tag), ctypes.sizeof(tag)
    ):
        raise ValueError
    if tag.FileAttributes & 0x0410:  # FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY
        raise ValueError

    parent = os.getppid()
    grant_fd = msvcrt.open_osfhandle(grant_h, os.O_RDONLY | os.O_BINARY)
    config_fd = msvcrt.open_osfhandle(config_h, os.O_RDONLY | os.O_BINARY)

    if report_entry and os.write(1, BOOTSTRAP_ENTRY) != len(BOOTSTRAP_ENTRY):
        raise ValueError
    grant = os.read(grant_fd, 1)
    if grant == b"":
        return 0
    if grant != b"\x01" or os.read(grant_fd, 1) != b"":
        raise ValueError

    parts, total = [], 0
    while True:
        chunk = os.read(config_fd, 65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_CONFIG_BYTES:
            raise ValueError
        parts.append(chunk)
    argv, cwd, env = _config_from_bytes(b"".join(parts), nonce, parent)
    if os.getppid() != parent:
        raise ValueError
    for fd in (grant_fd, config_fd):
        os.close(fd)

    final_argv = [
        *argv,
        "--control-in-handle",
        str(ctrl_in_h),
        "--control-out-handle",
        str(ctrl_out_h),
        "--source-handle",
        str(source_h),
    ]
    os.chdir(cwd)
    if __package__:
        from ._bootstrap import _exec_win32_inprocess
    else:
        from _bootstrap import _exec_win32_inprocess
    code = _exec_win32_inprocess(final_argv, cwd, env)
    if code is not None:
        return code

    from packages.resources._win32_job import (
        resume_and_close_thread,
        spawn_suspended_process,
        wait_process_handle,
    )

    hp, ht, _, _ = spawn_suspended_process(
        final_argv,
        cwd=cwd,
        env=env,
        inherit_handles=(ctrl_in_h, ctrl_out_h, source_h),
    )
    resume_and_close_thread(ht)
    while True:
        rc = wait_process_handle(hp, 50)
        if rc is not None:
            k32.CloseHandle(wintypes.HANDLE(hp))
            return rc


def _run() -> int:
    if IS_WINDOWS:
        return _run_win32()
    args = sys.argv
    report_entry = len(args) in (7, 9) and args[-1] == BOOTSTRAP_ENTRY_FLAG
    if report_entry:
        args = args[:-1]
    if len(args) not in (6, 8):
        raise ValueError
    if len(args) == 8:
        if args[6] != "--kinaiya-cgroup-v1":
            raise ValueError
        _, grant_s, config_s, nonce, control_s, source_s, _, enroll_s = args
        grant_fd, config_fd, control_fd, source_fd = (
            _descriptor(value) for value in (grant_s, config_s, control_s, source_s)
        )
        enroll_fd = _enrollment_fd(enroll_s)
        originals5 = (grant_fd, config_fd, control_fd, source_fd, enroll_fd)
        if len(set(originals5)) != 5 or _NONCE.fullmatch(nonce) is None:
            raise ValueError
        # Validate owner-provided write-only cgroup2 cgroup.procs before grant.
        _validate_enrollment(enroll_fd)
        try:
            if os.write(enroll_fd, b"0") != 1:
                raise ValueError
        except BaseException:
            try:
                os.close(enroll_fd)
            except BaseException:
                pass
            raise
        os.close(enroll_fd)
        _, grant_s, config_s, nonce, control_s, source_s = args[0:6]
        grant_fd, config_fd, control_fd, source_fd = (
            _descriptor(value) for value in (grant_s, config_s, control_s, source_s)
        )
        originals = (grant_fd, config_fd, control_fd, source_fd)
        if len(set(originals)) != 4 or _NONCE.fullmatch(nonce) is None:
            raise ValueError
    else:
        _, grant_s, config_s, nonce, control_s, source_s = args
        grant_fd, config_fd, control_fd, source_fd = (
            _descriptor(value) for value in (grant_s, config_s, control_s, source_s)
        )
        originals = (grant_fd, config_fd, control_fd, source_fd)
        if len(set(originals)) != 4 or _NONCE.fullmatch(nonce) is None:
            raise ValueError
    parent = os.getppid()
    if not stat.S_ISFIFO(os.fstat(grant_fd).st_mode) or not _read_only(grant_fd):
        raise ValueError
    if report_entry and os.write(1, BOOTSTRAP_ENTRY) != len(BOOTSTRAP_ENTRY):
        raise ValueError
    grant = os.read(grant_fd, 1)
    if grant == b"":
        return 0
    if grant != b"\x01" or os.read(grant_fd, 1) != b"":
        raise ValueError

    config_info, source_info = os.fstat(config_fd), os.fstat(source_fd)
    if (config_info.st_dev, config_info.st_ino) == (source_info.st_dev, source_info.st_ino):
        raise ValueError
    if not stat.S_ISREG(config_info.st_mode) or not 0 < config_info.st_size <= MAX_CONFIG_BYTES:
        raise ValueError
    if fcntl.fcntl(config_fd, fcntl.F_GET_SEALS) & _SEALS != _SEALS:
        raise ValueError
    if not stat.S_ISREG(source_info.st_mode) or not _read_only(source_fd):
        raise ValueError
    _control(control_fd)
    argv, cwd, env = _config(config_fd, config_info.st_size, nonce, parent)

    if os.getppid() != parent:
        raise ValueError
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0 or os.getppid() != parent:
        raise ValueError

    control_tmp = fcntl.fcntl(control_fd, fcntl.F_DUPFD_CLOEXEC, 5)
    source_tmp = fcntl.fcntl(source_fd, fcntl.F_DUPFD_CLOEXEC, 5)
    for fd in originals:
        os.close(fd)
    os.dup2(control_tmp, 3, inheritable=True)
    os.dup2(source_tmp, 4, inheritable=True)
    os.close(control_tmp)
    os.close(source_tmp)
    os.chdir(cwd)
    os.execve(argv[0], argv, env)
    return 2


def main() -> None:
    try:
        code = _run()
    except BaseException:
        code = 2
    os._exit(code)


if __name__ == "__main__":
    main()

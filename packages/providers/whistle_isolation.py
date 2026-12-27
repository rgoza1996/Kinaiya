"""Network fence for Whistle/Qwen3 workers (Linux seccomp-bpf, Windows AppContainer/LPAC).

This blocks new network channels and send-family/io_uring bypasses. It is not
a general hostile-code, filesystem or host-administrator sandbox.
"""

import ctypes
import errno
import platform
import socket
import sys

BLOCKED = (
    "socket",
    "socketpair",
    "connect",
    "sendto",
    "sendmsg",
    "sendmmsg",
    "recvfrom",
    "recvmsg",
    "recvmmsg",
    "socketcall",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "pidfd_getfd",
)
REQUIRED = {
    "socket",
    "socketpair",
    "connect",
    "sendto",
    "sendmsg",
    "sendmmsg",
    "recvfrom",
    "recvmsg",
    "recvmmsg",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "pidfd_getfd",
}


def _deny_network_win32() -> str:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    token_query = 0x0008
    token_is_appcontainer = 29
    token_capabilities = 30

    class _TOKEN_GROUPS(ctypes.Structure):
        _fields_ = [("GroupCount", wintypes.DWORD), ("Groups", ctypes.c_void_p)]

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)
    ):
        raise RuntimeError("Whistle Windows token inspection unavailable")
    try:
        is_ac = wintypes.DWORD(0)
        ret_len = wintypes.DWORD(0)
        if not advapi32.GetTokenInformation(
            token,
            token_is_appcontainer,
            ctypes.byref(is_ac),
            ctypes.sizeof(is_ac),
            ctypes.byref(ret_len),
        ):
            raise RuntimeError("Whistle AppContainer token status unavailable")
        if is_ac.value != 1:
            raise RuntimeError("Whistle Windows isolation requires AppContainer/LPAC token")

        cap_len = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, token_capabilities, None, 0, ctypes.byref(cap_len))
        if cap_len.value > 0:
            buf = ctypes.create_string_buffer(cap_len.value)
            if not advapi32.GetTokenInformation(
                token, token_capabilities, buf, cap_len.value, ctypes.byref(cap_len)
            ):
                raise RuntimeError("Whistle AppContainer capabilities unavailable")
            groups = ctypes.cast(buf, ctypes.POINTER(_TOKEN_GROUPS)).contents
            if groups.GroupCount != 0:
                raise RuntimeError("Whistle LPAC isolation requires zero network capabilities")
    finally:
        kernel32.CloseHandle(token)

    for family, addr in (
        (socket.AF_INET, ("1.1.1.1", 80)),
        (socket.AF_INET, ("127.0.0.1", 8760)),
        (socket.AF_INET6, ("2606:4700:4700::1111", 80)),
    ):
        conn = None
        try:
            conn = socket.socket(family, socket.SOCK_STREAM)
            conn.settimeout(0.25)
            conn.connect(addr)
        except OSError:
            continue
        else:
            raise RuntimeError("Whistle LPAC network isolation probe failed")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
    return "lpac-network-v1"


def deny_network():
    if sys.platform == "win32":
        return _deny_network_win32()
    if sys.platform != "linux" or platform.machine() != "x86_64" or sys.byteorder != "little":
        raise RuntimeError("Pinned Whistle isolation requires Linux x86_64")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        raise RuntimeError("Whistle no-new-privileges isolation unavailable")
    seccomp = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_syscall_resolve_name.restype = ctypes.c_int
    seccomp.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_void_p,
    ]
    seccomp.seccomp_rule_add_array.restype = ctypes.c_int
    seccomp.seccomp_attr_set.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32]
    seccomp.seccomp_attr_set.restype = ctypes.c_int
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_load.restype = ctypes.c_int
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    policy = seccomp.seccomp_init(0x7FFF0000)
    if not policy:
        raise RuntimeError("Whistle seccomp initialization failed")
    try:
        if seccomp.seccomp_attr_set(policy, 4, 1) != 0:  # SCMP_FLTATR_CTL_TSYNC
            raise RuntimeError("Whistle seccomp thread synchronization unavailable")
        for name in BLOCKED:
            number = seccomp.seccomp_syscall_resolve_name(name.encode())
            if number < 0:
                if name in REQUIRED:
                    raise RuntimeError("Required Whistle isolation syscall is unavailable")
                continue
            if (
                seccomp.seccomp_rule_add_array(policy, 0x00050000 | errno.EPERM, number, 0, None)
                != 0
            ):
                raise RuntimeError("Whistle isolation rule failed")
        if seccomp.seccomp_load(policy) != 0:
            raise RuntimeError("Whistle isolation could not be installed")
    finally:
        seccomp.seccomp_release(policy)
    for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
        try:
            connection = socket.socket(family, socket.SOCK_STREAM)
        except OSError as exc:
            if exc.errno != errno.EPERM:
                raise RuntimeError("Whistle isolation probe was inconclusive") from exc
        else:
            connection.close()
            raise RuntimeError("Whistle isolation probe failed")
    return "seccomp-network-v1"

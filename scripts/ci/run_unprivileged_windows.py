"""Run Windows CI commands under a non-elevated standard user token with short temp paths.

GitHub-hosted ``windows-latest`` runners execute as elevated ``runneradmin``,
which assigns ``BUILTIN\\Administrators`` as the NTFS owner of new files and
causes fail-closed elevation and owner-only ACL checks to refuse. This helper
uses ``SAFER_LEVELID_NORMALUSER`` with ``TokenOwner = TokenUser`` to drop
elevation for child processes without weakening any runtime security boundary.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import threading
from ctypes import wintypes
from pathlib import Path

_TOKEN_QUERY = 0x0008
_TOKEN_ADJUST_DEFAULT = 0x0080
_TOKEN_DUPLICATE = 0x0002
_TOKEN_ASSIGN_PRIMARY = 0x0001
_TOKEN_USER = 1
_TOKEN_OWNER = 4
_TOKEN_ELEVATION = 20

_SAFER_SCOPEID_USER = 2
_SAFER_LEVELID_NORMALUSER = 0x20000
_SAFER_LEVEL_OPEN = 1

_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_INFINITE = 0xFFFFFFFF
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_USER_STRUCT(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


class _TOKEN_OWNER_STRUCT(ctypes.Structure):
    _fields_ = [("Owner", ctypes.c_void_p)]


class _TOKEN_ELEVATION_STRUCT(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


def _setup_win32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)

    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [wintypes.HLOCAL]
    k32.LocalFree.restype = wintypes.HLOCAL
    k32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    k32.CreatePipe.restype = wintypes.BOOL
    k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    k32.SetHandleInformation.restype = wintypes.BOOL
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL

    adv.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetTokenInformation.restype = wintypes.BOOL
    adv.SetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    adv.SetTokenInformation.restype = wintypes.BOOL
    adv.GetLengthSid.argtypes = [ctypes.c_void_p]
    adv.GetLengthSid.restype = wintypes.DWORD
    adv.CopySid.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    adv.CopySid.restype = wintypes.BOOL
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    adv.ConvertStringSidToSidW.restype = wintypes.BOOL
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    adv.CheckTokenMembership.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
    ]
    adv.CheckTokenMembership.restype = wintypes.BOOL
    adv.SaferCreateLevel.argtypes = [
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    adv.SaferCreateLevel.restype = wintypes.BOOL
    adv.SaferComputeTokenFromLevel.argtypes = [
        ctypes.c_void_p,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    adv.SaferComputeTokenFromLevel.restype = wintypes.BOOL
    adv.SaferCloseLevel.argtypes = [ctypes.c_void_p]
    adv.SaferCloseLevel.restype = wintypes.BOOL
    adv.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    adv.CreateProcessAsUserW.restype = wintypes.BOOL
    return k32, adv


def _token_status(k32, adv) -> tuple[bool, bool, str, ctypes.Array[ctypes.c_char]]:
    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        elev = _TOKEN_ELEVATION_STRUCT()
        ret = wintypes.DWORD(0)
        if not adv.GetTokenInformation(
            token, _TOKEN_ELEVATION, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        needed = wintypes.DWORD(0)
        adv.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        user_buf = ctypes.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(
            token, _TOKEN_USER, user_buf, needed.value, ctypes.byref(needed)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        tok_user = ctypes.cast(user_buf, ctypes.POINTER(_TOKEN_USER_STRUCT)).contents
        sid_len = adv.GetLengthSid(tok_user.User.Sid)
        sid_buf = ctypes.create_string_buffer(sid_len)
        if not adv.CopySid(sid_len, sid_buf, tok_user.User.Sid):
            raise ctypes.WinError(ctypes.get_last_error())

        sid_str_ptr = wintypes.LPWSTR()
        if not adv.ConvertSidToStringSidW(sid_buf, ctypes.byref(sid_str_ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            user_sid_str = sid_str_ptr.value or ""
        finally:
            k32.LocalFree(sid_str_ptr)

        admin_sid = ctypes.c_void_p()
        if not adv.ConvertStringSidToSidW("S-1-5-32-544", ctypes.byref(admin_sid)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            is_admin = wintypes.BOOL(False)
            if not adv.CheckTokenMembership(None, admin_sid, ctypes.byref(is_admin)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            k32.LocalFree(admin_sid)

        return bool(elev.TokenIsElevated), bool(is_admin.value), user_sid_str, sid_buf
    finally:
        k32.CloseHandle(token)


def _prepare_work_temp(work_temp: Path, user_sid_str: str) -> Path:
    resolved = work_temp.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [
            "icacls",
            str(resolved),
            "/inheritance:r",
            "/grant:r",
            f"*{user_sid_str}:(OI)(CI)F",
            "*S-1-5-18:(OI)(CI)F",
            "*S-1-5-32-544:(OI)(CI)F",
            "/Q",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(f"icacls failed for {resolved}: {res.stdout}\n{res.stderr}")
    return resolved


def _build_env_block(env: dict[str, str]) -> bytes:
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    return ("\0".join(f"{k}={v}" for k, v in items) + "\0\0").encode("utf-16-le")


def _pump_pipe(k32, read_handle: int, target) -> None:
    buf = ctypes.create_string_buffer(8192)
    nread = wintypes.DWORD(0)
    try:
        while k32.ReadFile(read_handle, buf, len(buf), ctypes.byref(nread), None) and nread.value:
            target.write(buf.raw[: nread.value])
            target.flush()
    finally:
        k32.CloseHandle(read_handle)


def _spawn_unprivileged(k32, adv, cmd: list[str], env: dict[str, str], user_sid_buf) -> int:
    level = ctypes.c_void_p()
    if not adv.SaferCreateLevel(
        _SAFER_SCOPEID_USER, _SAFER_LEVELID_NORMALUSER, _SAFER_LEVEL_OPEN, ctypes.byref(level), None
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    normal_tok = wintypes.HANDLE()
    try:
        if not adv.SaferComputeTokenFromLevel(level, None, ctypes.byref(normal_tok), 0, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        adv.SaferCloseLevel(level)

    try:
        owner = _TOKEN_OWNER_STRUCT(Owner=ctypes.cast(user_sid_buf, ctypes.c_void_p))
        if not adv.SetTokenInformation(
            normal_tok, _TOKEN_OWNER, ctypes.byref(owner), ctypes.sizeof(owner)
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        sa = _SECURITY_ATTRIBUTES(
            nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
            lpSecurityDescriptor=None,
            bInheritHandle=True,
        )
        out_r = wintypes.HANDLE()
        out_w = wintypes.HANDLE()
        err_r = wintypes.HANDLE()
        err_w = wintypes.HANDLE()
        if not k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(sa), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        if not k32.CreatePipe(ctypes.byref(err_r), ctypes.byref(err_w), ctypes.byref(sa), 0):
            k32.CloseHandle(out_r)
            k32.CloseHandle(out_w)
            raise ctypes.WinError(ctypes.get_last_error())
        k32.SetHandleInformation(out_r, _HANDLE_FLAG_INHERIT, 0)
        k32.SetHandleInformation(err_r, _HANDLE_FLAG_INHERIT, 0)

        nul_in = k32.CreateFileW(
            "NUL",
            _GENERIC_READ,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE,
            ctypes.byref(sa),
            _OPEN_EXISTING,
            0,
            None,
        )
        if nul_in == _INVALID_HANDLE_VALUE or not nul_in:
            k32.CloseHandle(out_r)
            k32.CloseHandle(out_w)
            k32.CloseHandle(err_r)
            k32.CloseHandle(err_w)
            raise ctypes.WinError(ctypes.get_last_error())

        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        si.dwFlags = _STARTF_USESTDHANDLES
        si.hStdInput = nul_in
        si.hStdOutput = out_w
        si.hStdError = err_w

        cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(cmd))
        env_bytes = _build_env_block(env)
        env_buf = ctypes.create_string_buffer(env_bytes, len(env_bytes))
        pi = _PROCESS_INFORMATION()

        ok = adv.CreateProcessAsUserW(
            normal_tok,
            None,
            cmdline,
            None,
            None,
            True,
            _CREATE_UNICODE_ENVIRONMENT,
            env_buf,
            os.getcwd(),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        k32.CloseHandle(nul_in)
        k32.CloseHandle(out_w)
        k32.CloseHandle(err_w)
        if not ok:
            k32.CloseHandle(out_r)
            k32.CloseHandle(err_r)
            raise ctypes.WinError(ctypes.get_last_error())

        t_out = threading.Thread(
            target=_pump_pipe, args=(k32, out_r, sys.stdout.buffer), daemon=True
        )
        t_err = threading.Thread(
            target=_pump_pipe, args=(k32, err_r, sys.stderr.buffer), daemon=True
        )
        t_out.start()
        t_err.start()
        k32.CloseHandle(pi.hThread)
        k32.WaitForSingleObject(pi.hProcess, _INFINITE)
        exit_code = wintypes.DWORD(1)
        k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
        k32.CloseHandle(pi.hProcess)
        t_out.join(timeout=10)
        t_err.join(timeout=10)
        return int(exit_code.value)
    finally:
        k32.CloseHandle(normal_tok)


def _verify_child() -> int:
    k32, adv = _setup_win32()
    elevated, is_admin, user_sid_str, _ = _token_status(k32, adv)
    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from core.platform.security import ensure_owner_dir, verify_owner_only

    temp_root = Path(os.environ["TEMP"])
    probe_dir = temp_root / f"kinaiya-unpriv-probe-{os.getpid()}"
    owner_matches_user = False
    try:
        ensure_owner_dir(probe_dir)
        verify_owner_only(probe_dir, is_dir=True, label=str(probe_dir))
        owner_matches_user = True
    finally:
        if probe_dir.exists():
            try:
                probe_dir.rmdir()
            except OSError:
                pass
    payload = {
        "elevated": elevated,
        "is_admin": is_admin,
        "user_sid": user_sid_str,
        "owner_matches_user": owner_matches_user,
        "temp": str(temp_root),
    }
    print(json.dumps(payload))
    return 0 if (not elevated and not is_admin and owner_matches_user) else 1


def main(argv: list[str] | None = None) -> int:
    if sys.platform != "win32":
        raise SystemExit("run_unprivileged_windows.py is Windows-only")

    raw_args = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw_args:
        sep = raw_args.index("--")
        opts_argv = raw_args[:sep]
        cmd = raw_args[sep + 1 :]
    else:
        opts_argv = raw_args
        cmd = []

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work-temp", type=Path, default=None)
    parser.add_argument("--verify-unprivileged", action="store_true")
    parser.add_argument("--_verify-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(opts_argv)

    if args._verify_child:
        return _verify_child()

    if args.verify_unprivileged:
        cmd = [sys.executable, str(Path(__file__).resolve()), "--_verify-child"]
    elif not cmd:
        parser.error("missing command after --")

    k32, adv = _setup_win32()
    elevated, is_admin, user_sid_str, user_sid_buf = _token_status(k32, adv)
    env = os.environ.copy()
    child_temp: Path | None = None
    if args.work_temp is not None:
        base_temp = _prepare_work_temp(args.work_temp, user_sid_str)
        child_temp = base_temp / "t"
        env["TEMP"] = str(child_temp)
        env["TMP"] = str(child_temp)

    if elevated or is_admin:
        if child_temp is not None:
            wrapped = [
                sys.executable,
                "-c",
                (
                    "import pathlib, subprocess, sys; "
                    "pathlib.Path(sys.argv[1]).mkdir(parents=True, exist_ok=True); "
                    "raise SystemExit(subprocess.call(sys.argv[2:]))"
                ),
                str(child_temp),
                *cmd,
            ]
        else:
            wrapped = cmd
        return _spawn_unprivileged(k32, adv, wrapped, env, user_sid_buf)

    if child_temp is not None:
        child_temp.mkdir(parents=True, exist_ok=True)
    return subprocess.call(cmd, env=env)


if __name__ == "__main__":
    raise SystemExit(main())

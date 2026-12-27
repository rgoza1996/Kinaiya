"""Run Windows CI commands under a disposable non-elevated standard local user.

GitHub-hosted ``windows-latest`` runners execute as the built-in Administrator
(``runneradmin``, RID ``-500``), where ``SAFER_LEVELID_NORMALUSER`` clears
``Administrators`` membership but Windows keeps ``TokenIsElevated == 1``. This
helper provisions a disposable standard local user (``Users`` group only) and
launches CI steps via ``CreateProcessWithLogonW(..., LOGON_WITH_PROFILE, ...)``
with clean short temp directories so fail-closed elevation, owner-only ACL, and
``AF_UNIX`` path-length checks run unmodified.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import secrets
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_ELEVATION = 20

_LOGON_WITH_PROFILE = 0x00000001
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_WAIT_TIMEOUT = 0x00000102


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


_FOLDERID_PROFILE = _GUID(
    0x5E6C858F, 0x0E22, 0x4760, (ctypes.c_ubyte * 8)(0x9A, 0xFE, 0xEA, 0x33, 0x17, 0xB6, 0x71, 0x73)
)
_FOLDERID_LOCAL_APPDATA = _GUID(
    0xF1B32785, 0x6FBA, 0x4FCF, (ctypes.c_ubyte * 8)(0x9D, 0x55, 0x7B, 0x8E, 0x7F, 0x15, 0x70, 0x91)
)
_FOLDERID_ROAMING_APPDATA = _GUID(
    0x3EB685DB, 0x65F9, 0x4CF6, (ctypes.c_ubyte * 8)(0xA0, 0x3A, 0xE3, 0xEF, 0x65, 0x72, 0x9F, 0x3D)
)


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class _TOKEN_USER_STRUCT(ctypes.Structure):
    _fields_ = [("User", _SID_AND_ATTRIBUTES)]


class _TOKEN_ELEVATION_STRUCT(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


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
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)

    k32.GetCurrentProcess.argtypes = []
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [wintypes.HLOCAL]
    k32.LocalFree.restype = wintypes.HLOCAL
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
    adv.LookupAccountNameW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.LookupAccountNameW.restype = wintypes.BOOL
    adv.GetUserNameW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    adv.GetUserNameW.restype = wintypes.BOOL
    adv.CreateProcessWithLogonW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    adv.CreateProcessWithLogonW.restype = wintypes.BOOL

    shell32.SHGetKnownFolderPath.argtypes = [
        ctypes.POINTER(_GUID),
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    shell32.SHGetKnownFolderPath.restype = ctypes.c_long
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    return k32, adv, shell32, ole32


def _known_folder(shell32, ole32, guid: _GUID) -> str:
    ptr = wintypes.LPWSTR()
    hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(ptr))
    if hr != 0 or not ptr.value:
        raise OSError(f"SHGetKnownFolderPath failed with HRESULT 0x{hr & 0xFFFFFFFF:08x}")
    try:
        return ptr.value
    finally:
        ole32.CoTaskMemFree(ptr)


def _current_username(adv) -> str:
    size = wintypes.DWORD(256)
    buf = ctypes.create_unicode_buffer(size.value)
    if not adv.GetUserNameW(buf, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    return buf.value


def _token_status(k32, adv) -> tuple[bool, bool, str]:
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

        return bool(elev.TokenIsElevated), bool(is_admin.value), user_sid_str
    finally:
        k32.CloseHandle(token)


def _lookup_sid_string(k32, adv, username: str) -> str:
    sid_size = wintypes.DWORD(0)
    dom_size = wintypes.DWORD(0)
    use = wintypes.DWORD(0)
    adv.LookupAccountNameW(
        None,
        username,
        None,
        ctypes.byref(sid_size),
        None,
        ctypes.byref(dom_size),
        ctypes.byref(use),
    )
    if sid_size.value == 0:
        raise ctypes.WinError(ctypes.get_last_error())
    sid_buf = ctypes.create_string_buffer(sid_size.value)
    dom_buf = ctypes.create_unicode_buffer(max(dom_size.value, 1))
    if not adv.LookupAccountNameW(
        None,
        username,
        sid_buf,
        ctypes.byref(sid_size),
        dom_buf,
        ctypes.byref(dom_size),
        ctypes.byref(use),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    sid_str_ptr = wintypes.LPWSTR()
    if not adv.ConvertSidToStringSidW(sid_buf, ctypes.byref(sid_str_ptr)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return sid_str_ptr.value or ""
    finally:
        k32.LocalFree(sid_str_ptr)


def _run_icacls(args: list[str], label: str) -> None:
    res = subprocess.run(["icacls", *args], capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"icacls failed for {label}: {res.stdout}\n{res.stderr}")


def _prepare_work_temp(work_temp: Path, sid_str: str) -> Path:
    resolved = work_temp.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    (resolved / "logs").mkdir(parents=True, exist_ok=True)
    _run_icacls(
        [
            str(resolved),
            "/inheritance:r",
            "/grant:r",
            f"*{sid_str}:(OI)(CI)F",
            "*S-1-5-18:(OI)(CI)F",
            "*S-1-5-32-544:(OI)(CI)F",
            "/Q",
        ],
        str(resolved),
    )
    return resolved


def _setup_ci_user(
    creds_file: Path,
    work_temp: Path,
    grant_rx: list[Path],
    grant_rw: list[Path],
    grant_full: list[Path],
) -> int:
    k32, adv, _, _ = _setup_win32()
    username = f"kci_{secrets.token_hex(3)}"
    password = f"K!{secrets.token_urlsafe(15)}9aZ"

    # Best-effort start of Secondary Logon service required by CreateProcessWithLogonW.
    subprocess.run(["sc", "start", "seclogon"], capture_output=True, text=True, timeout=30)

    add = subprocess.run(
        ["net", "user", username, password, "/add", "/y"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if add.returncode != 0:
        raise RuntimeError(f"Failed creating disposable CI user {username} (rc={add.returncode})")

    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"Set-LocalUser -Name '{username}' -PasswordNeverExpires $true",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )

    ci_sid = _lookup_sid_string(k32, adv, username)
    _prepare_work_temp(work_temp, ci_sid)
    for path in grant_rx:
        _run_icacls([str(path.resolve()), "/grant", f"*{ci_sid}:(OI)(CI)RX", "/Q"], str(path))
    for path in grant_rw:
        _run_icacls([str(path.resolve()), "/grant", f"*{ci_sid}:(OI)(CI)M", "/Q"], str(path))
    for path in grant_full:
        _run_icacls([str(path.resolve()), "/grant", f"*{ci_sid}:(OI)(CI)F", "/Q"], str(path))

    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from core.platform.security import harden_owner_only

    creds_resolved = creds_file.resolve()
    creds_resolved.parent.mkdir(parents=True, exist_ok=True)
    creds_resolved.write_text(
        json.dumps({"username": username, "password": password, "sid": ci_sid}),
        encoding="utf-8",
    )
    harden_owner_only(creds_resolved, is_dir=False)
    print(json.dumps({"username": username, "sid": ci_sid}))
    return 0


def _cleanup_ci_user(creds_file: Path) -> int:
    if not creds_file.exists():
        return 0
    try:
        data = json.loads(creds_file.read_text(encoding="utf-8"))
        username = data.get("username")
        if isinstance(username, str) and username.startswith("kci_"):
            subprocess.run(
                ["net", "user", username, "/delete"],
                capture_output=True,
                text=True,
                timeout=30,
            )
    finally:
        try:
            creds_file.unlink(missing_ok=True)
        except OSError:
            pass
    return 0


def _build_env_block(env: dict[str, str]) -> bytes:
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    return ("\0".join(f"{k}={v}" for k, v in items) + "\0\0").encode("utf-16-le")


def _drain_file(path: Path, offset: int, target) -> int:
    if not path.exists():
        return offset
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            chunk = fh.read()
            if chunk:
                target.write(chunk)
                target.flush()
                return offset + len(chunk)
    except OSError:
        pass
    return offset


def _spawn_as_ci_user(
    k32,
    adv,
    creds_file: Path,
    work_temp: Path,
    cmd: list[str],
) -> int:
    data = json.loads(creds_file.read_text(encoding="utf-8"))
    username = str(data["username"])
    password = str(data["password"])

    resolved_temp = work_temp.resolve()
    logs_dir = resolved_temp / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()}-{secrets.token_hex(4)}"
    out_log = logs_dir / f"out-{token}.log"
    err_log = logs_dir / f"err-{token}.log"
    cmd_file = logs_dir / f"cmd-{token}.json"
    child_temp = resolved_temp / "t"
    cmd_file.write_text(json.dumps(cmd), encoding="utf-8")

    env = os.environ.copy()
    for key in (
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "HOME",
        "USERNAME",
        "HOMEDRIVE",
        "HOMEPATH",
    ):
        env.pop(key, None)
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "safe.directory"
    env["GIT_CONFIG_VALUE_0"] = "*"

    wrapped = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--_exec-child",
        "--out-log",
        str(out_log),
        "--err-log",
        str(err_log),
        "--temp-dir",
        str(child_temp),
        "--cmd-file",
        str(cmd_file),
    ]
    cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(wrapped))
    env_bytes = _build_env_block(env)
    env_buf = ctypes.create_string_buffer(env_bytes, len(env_bytes))
    si = _STARTUPINFOW()
    si.cb = ctypes.sizeof(_STARTUPINFOW)
    pi = _PROCESS_INFORMATION()

    ok = adv.CreateProcessWithLogonW(
        username,
        ".",
        password,
        _LOGON_WITH_PROFILE,
        None,
        cmdline,
        _CREATE_UNICODE_ENVIRONMENT | _CREATE_NO_WINDOW,
        env_buf,
        os.getcwd(),
        ctypes.byref(si),
        ctypes.byref(pi),
    )
    if not ok:
        cmd_file.unlink(missing_ok=True)
        raise ctypes.WinError(ctypes.get_last_error())

    k32.CloseHandle(pi.hThread)
    out_off = 0
    err_off = 0
    try:
        while k32.WaitForSingleObject(pi.hProcess, 100) == _WAIT_TIMEOUT:
            out_off = _drain_file(out_log, out_off, sys.stdout.buffer)
            err_off = _drain_file(err_log, err_off, sys.stderr.buffer)
            time.sleep(0.05)
        _drain_file(out_log, out_off, sys.stdout.buffer)
        _drain_file(err_log, err_off, sys.stderr.buffer)
        exit_code = wintypes.DWORD(1)
        k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
        return int(exit_code.value)
    finally:
        k32.CloseHandle(pi.hProcess)
        for p in (out_log, err_log, cmd_file):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def _exec_child(out_log: Path, err_log: Path, temp_dir: Path, cmd: list[str]) -> int:
    _, adv, shell32, ole32 = _setup_win32()
    profile = _known_folder(shell32, ole32, _FOLDERID_PROFILE)
    local_appdata = _known_folder(shell32, ole32, _FOLDERID_LOCAL_APPDATA)
    roaming_appdata = _known_folder(shell32, ole32, _FOLDERID_ROAMING_APPDATA)
    username = _current_username(adv)

    child_env = os.environ.copy()
    child_env["USERPROFILE"] = profile
    child_env["HOME"] = profile
    child_env["LOCALAPPDATA"] = local_appdata
    child_env["APPDATA"] = roaming_appdata
    child_env["USERNAME"] = username
    child_env["TEMP"] = str(temp_dir)
    child_env["TMP"] = str(temp_dir)

    temp_dir.mkdir(parents=True, exist_ok=True)
    with out_log.open("wb", buffering=0) as out_f, err_log.open("wb", buffering=0) as err_f:
        rc = subprocess.call(
            cmd,
            stdout=out_f,
            stderr=err_f,
            stdin=subprocess.DEVNULL,
            env=child_env,
        )
        out_f.flush()
        err_f.flush()
        return int(rc)


def _verify_child() -> int:
    k32, adv, _, _ = _setup_win32()
    elevated, is_admin, user_sid_str = _token_status(k32, adv)
    username = _current_username(adv)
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
        "username": username,
        "elevated": elevated,
        "is_admin": is_admin,
        "user_sid": user_sid_str,
        "owner_matches_user": owner_matches_user,
        "temp": str(temp_root),
        "localappdata": os.environ.get("LOCALAPPDATA", ""),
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
    parser.add_argument("--setup-ci-user", type=Path, default=None)
    parser.add_argument("--cleanup-ci-user", type=Path, default=None)
    parser.add_argument("--ci-user-file", type=Path, default=None)
    parser.add_argument("--grant-rx", type=Path, action="append", default=[])
    parser.add_argument("--grant-rw", type=Path, action="append", default=[])
    parser.add_argument("--grant-full", type=Path, action="append", default=[])
    parser.add_argument("--work-temp", type=Path, default=None)
    parser.add_argument("--verify-unprivileged", action="store_true")
    parser.add_argument("--_verify-child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_exec-child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--out-log", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--err-log", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--temp-dir", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--cmd-file", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(opts_argv)

    if args._verify_child:
        return _verify_child()
    if args._exec_child:
        if args.out_log is None or args.err_log is None or args.temp_dir is None:
            parser.error("missing internal _exec-child arguments")
        if args.cmd_file is not None:
            loaded = json.loads(args.cmd_file.read_text(encoding="utf-8"))
            if (
                not isinstance(loaded, list)
                or not loaded
                or not all(isinstance(a, str) for a in loaded)
            ):
                parser.error("--cmd-file must contain a non-empty JSON list of strings")
            exec_cmd = loaded
        else:
            if not cmd:
                parser.error("missing internal _exec-child command")
            exec_cmd = cmd
        return _exec_child(args.out_log, args.err_log, args.temp_dir, exec_cmd)
    if args.cleanup_ci_user is not None:
        return _cleanup_ci_user(args.cleanup_ci_user)
    if args.setup_ci_user is not None:
        if args.work_temp is None:
            parser.error("--setup-ci-user requires --work-temp")
        return _setup_ci_user(
            args.setup_ci_user,
            args.work_temp,
            args.grant_rx,
            args.grant_rw,
            args.grant_full,
        )

    if args.verify_unprivileged:
        cmd = [sys.executable, str(Path(__file__).resolve()), "--_verify-child"]
    elif not cmd:
        parser.error("missing command after --")

    k32, adv, _, _ = _setup_win32()
    elevated, is_admin, user_sid_str = _token_status(k32, adv)

    if elevated or is_admin:
        if args.ci_user_file is None or args.work_temp is None:
            raise RuntimeError("Elevated Windows execution requires --ci-user-file and --work-temp")
        return _spawn_as_ci_user(k32, adv, args.ci_user_file, args.work_temp, cmd)

    env = os.environ.copy()
    if args.work_temp is not None:
        base_temp = _prepare_work_temp(args.work_temp, user_sid_str)
        child_temp = base_temp / "t"
        child_temp.mkdir(parents=True, exist_ok=True)
        env["TEMP"] = str(child_temp)
        env["TMP"] = str(child_temp)
    return subprocess.call(cmd, env=env)


if __name__ == "__main__":
    raise SystemExit(main())

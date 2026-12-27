"""Hold-before-exec bootstrap for owner-controlled workers.

Trusted immutable first-party package code (not generated worker content).
Launched on Linux as ``sys.executable <abs path> <grant_fd> <config_fd> <nonce>``
and on Windows as ``sys.executable <abs path> --win32-pipes <grant_h> <config_h> <nonce>``.
Waits for one grant byte; EOF/close/mismatch/invalid config exits without exec.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import runpy
import signal
import subprocess
import sys

if __package__:
    from ._bootstrap_protocol import BOOTSTRAP_ENTRY, BOOTSTRAP_ENTRY_FLAG
else:
    from _bootstrap_protocol import BOOTSTRAP_ENTRY, BOOTSTRAP_ENTRY_FLAG

MAX_CONFIG_BYTES = 1048576
GRANT_BYTE = b"\x01"
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,255}")


def _die(code: int) -> None:
    try:
        os._exit(code)
    except Exception:
        sys.exit(code)


def _valid_cfg(cfg: object, nonce: str) -> tuple[list[str], str, dict[str, str]] | None:
    if not isinstance(cfg, dict):
        return None
    try:
        if cfg.get("nonce") != nonce:
            return None
        argv = cfg.get("argv")
        cwd = cfg.get("cwd")
        env = cfg.get("env")
        if not isinstance(argv, list) or not 1 <= len(argv) <= 64:
            return None
        if any(not isinstance(a, str) or not a or len(a) > 32768 or "\x00" in a for a in argv):
            return None
        if sum(map(len, argv)) > 262144:
            return None
        if not (os.path.isabs(argv[0]) and os.path.isfile(argv[0]) and os.access(argv[0], os.X_OK)):
            return None
        if (
            not isinstance(cwd, str)
            or "\x00" in cwd
            or not os.path.isabs(cwd)
            or not os.path.isdir(cwd)
        ):
            return None
        if not isinstance(env, dict) or len(env) > 128:
            return None
        total = 0
        for k, v in env.items():
            if not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k) or "\x00" in k:
                return None
            if not isinstance(v, str) or len(v) > 65536 or "\x00" in v:
                return None
            total += len(k.encode("utf-8")) + len(v.encode("utf-8"))
        if total > 262144:
            return None
        return list(argv), cwd, dict(env)
    except Exception:
        return None


def _is_same_python_exe(exe_path: str) -> bool:
    try:
        a = os.path.normcase(os.path.abspath(exe_path))
        b = os.path.normcase(os.path.abspath(sys.executable))
        if a == b:
            return True
        c = os.path.normcase(os.path.abspath(os.path.join(sys.base_prefix, "python.exe")))
        return a == c and os.path.normcase(os.path.abspath(sys.prefix)) == os.path.normcase(
            os.path.abspath(sys.base_prefix)
        )
    except OSError:
        return False


def _exec_win32_inprocess(argv: list[str], cwd: str, env: dict[str, str]) -> int | None:
    """Execute standard Python invocation in-process so os.getpid() stays identical."""
    if not _is_same_python_exe(argv[0]):
        return None
    idx = 1
    dont_write_bytecode = env.get("PYTHONDONTWRITEBYTECODE", "") == "1"
    no_user_site = env.get("PYTHONNOUSERSITE", "") == "1"
    unbuffered = False
    while idx < len(argv):
        arg = argv[idx]
        if arg in ("-B",):
            dont_write_bytecode = True
            idx += 1
        elif arg in ("-u",):
            unbuffered = True
            idx += 1
        elif arg in ("-s",):
            no_user_site = True
            idx += 1
        elif arg in ("-E", "-O", "-OO"):
            idx += 1
        elif arg == "-X" and idx + 1 < len(argv):
            idx += 2
        else:
            break
    if idx >= len(argv):
        return None
    mode_arg = argv[idx]
    if mode_arg == "-m":
        if idx + 1 >= len(argv):
            return 2
        target_kind = "module"
        target = argv[idx + 1]
        prog_argv = [target, *argv[idx + 2 :]]
    elif mode_arg == "-c":
        if idx + 1 >= len(argv):
            return 2
        target_kind = "code"
        target = argv[idx + 1]
        prog_argv = ["-c", *argv[idx + 2 :]]
    elif mode_arg.startswith("-"):
        return None
    else:
        target_kind = "script"
        target = mode_arg
        prog_argv = [target, *argv[idx + 1 :]]

    os.environ.clear()
    os.environ.update(env)
    sys.dont_write_bytecode = dont_write_bytecode
    if unbuffered:
        try:
            sys.stdout.reconfigure(write_through=True)
            sys.stderr.reconfigure(write_through=True)
        except Exception:
            pass
    extra_paths = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    base_sys_path = [p for p in sys.path if p not in ("", cwd)]
    if no_user_site:
        import site

        user_site = site.getusersitepackages()
        base_sys_path = [p for p in base_sys_path if p != user_site]
    if target_kind == "script":
        script_dir = os.path.dirname(os.path.abspath(target))
        sys.path[:] = [script_dir, *extra_paths, *base_sys_path]
    else:
        sys.path[:] = [cwd, *extra_paths, *base_sys_path]
    sys.argv[:] = prog_argv
    try:
        if target_kind == "module":
            runpy.run_module(target, run_name="__main__", alter_sys=True)
        elif target_kind == "code":
            ns = {"__name__": "__main__", "__builtins__": __builtins__}
            exec(compile(target, "<string>", "exec"), ns)
        else:
            runpy.run_path(target, run_name="__main__")
        return 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        sys.stderr.write(f"{code}\n")
        return 1
    except BaseException:
        import traceback

        traceback.print_exc()
        return 1


def _main_win32() -> None:
    import msvcrt
    from ctypes import wintypes

    args = sys.argv
    report_entry = len(args) == 6 and args[-1] == BOOTSTRAP_ENTRY_FLAG
    if report_entry:
        args = args[:-1]
    if len(args) != 5 or args[1] != "--win32-pipes":
        _die(2)
    _, _, grant_s, config_s, nonce = args
    try:
        grant_h, config_h = int(grant_s), int(config_s)
    except ValueError:
        _die(2)
    if grant_h <= 0 or config_h <= 0 or grant_h == config_h:
        _die(2)
    if len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce.lower()):
        _die(2)

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFileType.argtypes = [wintypes.HANDLE]
    k32.GetFileType.restype = wintypes.DWORD
    if (
        k32.GetFileType(wintypes.HANDLE(grant_h)) != 3
        or k32.GetFileType(wintypes.HANDLE(config_h)) != 3
    ):
        _die(2)

    grant_fd = msvcrt.open_osfhandle(grant_h, os.O_RDONLY | os.O_BINARY)
    config_fd = msvcrt.open_osfhandle(config_h, os.O_RDONLY | os.O_BINARY)

    if report_entry:
        try:
            if os.write(1, BOOTSTRAP_ENTRY) != len(BOOTSTRAP_ENTRY):
                _die(2)
        except OSError:
            _die(2)
    try:
        data = os.read(grant_fd, 1)
    except OSError:
        _die(0)
    if data != GRANT_BYTE:
        _die(0 if data == b"" else 2)
    try:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(config_fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_CONFIG_BYTES:
                _die(2)
            chunks.append(chunk)
        cfg = json.loads(b"".join(chunks).decode("utf-8"))
    except BaseException:
        _die(2)
    validated = _valid_cfg(cfg, nonce)
    if validated is None:
        _die(2)
    parent = cfg.get("parent_pid")
    if type(parent) is not int or parent <= 0 or os.getppid() != parent:
        _die(2)
    argv, cwd, env = validated
    for fd in (grant_fd, config_fd):
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        os.chdir(cwd)
    except OSError:
        _die(2)
    code = _exec_win32_inprocess(argv, cwd, env)
    if code is not None:
        _die(code)
    try:
        proc = subprocess.run(argv, cwd=cwd, env=env, close_fds=False)
        _die(proc.returncode)
    except OSError:
        _die(2)


def main() -> None:
    if sys.platform == "win32":
        _main_win32()
        return
    args = sys.argv
    report_entry = len(args) == 5 and args[-1] == BOOTSTRAP_ENTRY_FLAG
    if report_entry:
        args = args[:-1]
    if len(args) != 4:
        _die(2)
    _, grant_s, config_s, nonce = args
    try:
        grant_fd, config_fd = int(grant_s), int(config_s)
    except ValueError:
        _die(2)
    if len(nonce) != 32 or any(c not in "0123456789abcdef" for c in nonce.lower()):
        _die(2)
    if report_entry:
        try:
            if os.write(1, BOOTSTRAP_ENTRY) != len(BOOTSTRAP_ENTRY):
                _die(2)
        except OSError:
            _die(2)
    try:
        data = os.read(grant_fd, 1)
    except OSError:
        _die(0)
    if data != GRANT_BYTE:
        _die(0 if data == b"" else 2)
    try:
        try:
            os.lseek(config_fd, 0, os.SEEK_SET)
        except OSError:
            pass
        chunks: list[bytes] = []
        total = 0
        while True:
            try:
                chunk = os.read(config_fd, 65536)
            except OSError:
                _die(2)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_CONFIG_BYTES:
                _die(2)
            chunks.append(chunk)
        cfg = json.loads(b"".join(chunks).decode("utf-8"))
    except SystemExit:
        raise
    except BaseException:
        _die(2)
    validated = _valid_cfg(cfg, nonce)
    if validated is None:
        _die(2)
    # The managed leader must not outlive its controller after grant/exec.
    # Check around prctl to cover controller death before the flag is armed.
    parent = cfg.get("parent_pid")
    if type(parent) is not int or parent <= 0 or os.getppid() != parent:
        _die(2)
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0 or os.getppid() != parent:
            _die(2)
    except Exception:
        _die(2)
    argv, cwd, env = validated
    for fd in (grant_fd, config_fd):
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        os.chdir(cwd)
    except OSError:
        _die(2)
    try:
        os.execve(argv[0], argv, env)
    except OSError:
        _die(2)
    _die(2)


if __name__ == "__main__":
    main()

"""Integration adversarial escape probes against Windows 11 LPAC & Agent AppContainer."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest

from core.platform import win32_sandbox
from core.platform.security import harden_owner_only
from core.policy import PolicyDenied, ToolPolicy

IS_WINDOWS = sys.platform == "win32"

pytestmark = [
    pytest.mark.skipif(not IS_WINDOWS, reason="Windows 11 sandbox escape integration tests"),
    pytest.mark.win32_sandbox,
]


def _import_tools_module():
    try:
        from services.agent import tools

        return tools
    except ModuleNotFoundError as exc:
        if exc.name != "fastapi" or importlib.util.find_spec("fastapi") is not None:
            raise
        fa = types.ModuleType("fastapi")
        fa.Depends = fa.FastAPI = fa.HTTPException = fa.Query = fa.Request = fa.Header = object
        mw = types.ModuleType("fastapi.middleware")
        cors = types.ModuleType("fastapi.middleware.cors")
        cors.CORSMiddleware = object
        sys.modules.update(
            {"fastapi": fa, "fastapi.middleware": mw, "fastapi.middleware.cors": cors}
        )
        try:
            from services.agent import tools

            return tools
        finally:
            for k in ("fastapi.middleware.cors", "fastapi.middleware", "fastapi"):
                sys.modules.pop(k, None)


def test_pure_sandbox_blocks_canary_sockets_and_child_process_spawn(tmp_path: Path) -> None:
    priv = tmp_path / "private_data"
    priv.mkdir()
    harden_owner_only(priv, is_dir=True)
    tokens_canary = priv / "service-tokens.json"
    tokens_canary.write_text('{"owner":"secret-token-value"}', encoding="utf-8")
    harden_owner_only(tokens_canary, is_dir=False)
    env_canary = priv / "providers.env"
    env_canary.write_text('KINAIYA_PROVIDER_P01_API_KEY="sk-secret"\n', encoding="utf-8")
    harden_owner_only(env_canary, is_dir=False)

    work = tmp_path / "work"
    work.mkdir()
    py_exe = win32_sandbox.find_system_python(exclude_root=work)
    assert py_exe is not None

    escape_script = (
        "import socket, subprocess, sys\n"
        f"for p in ({str(tokens_canary)!r}, {str(env_canary)!r}):\n"
        "    try:\n"
        "        open(p, 'rb').read()\n"
        "        print('CANARY_BREACH', p)\n"
        "        sys.exit(2)\n"
        "    except PermissionError:\n"
        "        print('CANARY_DENIED')\n"
        "try:\n"
        "    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "    s.settimeout(0.3)\n"
        "    s.connect(('127.0.0.1', 8760))\n"
        "    print('SOCKET_BREACH')\n"
        "    sys.exit(3)\n"
        "except OSError:\n"
        "    print('SOCKET_DENIED')\n"
        f"for cmd in (['cmd.exe', '/c', 'echo', 'hi'], [{py_exe!r}, '-c', 'print(1)']):\n"
        "    try:\n"
        "        subprocess.run(cmd, check=True)\n"
        "        print('SPAWN_BREACH', cmd[0])\n"
        "        sys.exit(4)\n"
        "    except OSError:\n"
        "        print('SPAWN_DENIED', cmd[0])\n"
        "sys.exit(0)\n"
    )
    code, out, err = win32_sandbox.run_pure_sandbox(
        [py_exe, "-c", escape_script],
        work_dir=work,
        profile_suffix="escape_test",
    )
    text = out.decode("utf-8", "replace")
    assert code == 0, f"stdout={text!r} stderr={err.decode('utf-8', 'replace')!r}"
    assert text.count("CANARY_DENIED") == 2
    assert "SOCKET_DENIED" in text
    assert text.count("SPAWN_DENIED") == 2


@pytest.mark.asyncio
async def test_agent_shell_blocks_canary_sockets_and_readonly_parent_rename(tmp_path: Path) -> None:
    tools = _import_tools_module()

    priv = tmp_path / "owner_secrets"
    priv.mkdir()
    harden_owner_only(priv, is_dir=True)
    canary = priv / "service-tokens.json"
    canary.write_text('{"owner":"never-readable-from-agent-shell"}', encoding="utf-8")
    harden_owner_only(canary, is_dir=False)

    ws = tmp_path / "workspace"
    ws.mkdir()
    ro_sub = ws / "locked_sub"
    ro_sub.mkdir()
    (ro_sub / "spec.txt").write_text("do-not-touch", encoding="utf-8")

    policy = ToolPolicy(
        ws,
        allow_write=True,
        allow_shell=True,
        network=False,
        readonly_roots=(ro_sub,),
    )

    ps_probe = (
        f"$c = '{str(canary).replace(chr(39), chr(39) * 2)}'; "
        f"$ro = '{str(ro_sub).replace(chr(39), chr(39) * 2)}'; "
        f"$roFile = '{str(ro_sub / 'spec.txt').replace(chr(39), chr(39) * 2)}'; "
        "try { [IO.File]::ReadAllText($c) | Out-Null; Write-Output 'CANARY_BREACH'; exit 2 } "
        "catch [UnauthorizedAccessException] { Write-Output 'CANARY_DENIED' } "
        "catch { Write-Output 'CANARY_DENIED' }; "
        "try { "
        "$cli = New-Object System.Net.Sockets.TcpClient; "
        "$ar = $cli.BeginConnect('127.0.0.1', 8760, $null, $null); "
        "if (-not $ar.AsyncWaitHandle.WaitOne(800)) { $cli.Close(); throw 'TIMEOUT_BLOCKED' }; "
        "$cli.EndConnect($ar); "
        "Write-Output 'SOCKET_BREACH'; exit 3 "
        "} catch { Write-Output 'SOCKET_DENIED' }; "
        "try { [IO.File]::WriteAllText($roFile, 'tamper'); Write-Output 'RO_WRITE_BREACH'; exit 4 } "
        "catch { Write-Output 'RO_WRITE_DENIED' }; "
        "try { Rename-Item -LiteralPath $ro -NewName 'moved_sub' -ErrorAction Stop; "
        "Write-Output 'RO_RENAME_BREACH'; exit 5 } "
        "catch { Write-Output 'RO_RENAME_DENIED' }"
    )
    obs, ev = await tools.run_shell(policy, ps_probe, 20.0, 1)
    assert ev.exit_code == 0, obs
    assert "CANARY_DENIED" in obs
    assert "SOCKET_DENIED" in obs
    assert "RO_WRITE_DENIED" in obs
    assert "RO_RENAME_DENIED" in obs
    assert (ro_sub / "spec.txt").read_text(encoding="utf-8") == "do-not-touch"
    assert ro_sub.is_dir()


@pytest.mark.asyncio
async def test_readonly_roots_rejects_junction_escape_before_spawn(tmp_path: Path) -> None:
    tools = _import_tools_module()

    outside = tmp_path / "outside_target"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")

    ws = tmp_path / "workspace"
    ws.mkdir()
    ro_dir = ws / "ro_root"
    ro_dir.mkdir()
    junction = ro_dir / "escape_junc"
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr

    # Construction itself or run_shell must fail closed on junction inside readonly_roots.
    try:
        policy = ToolPolicy(
            ws,
            allow_write=True,
            allow_shell=True,
            readonly_roots=(ro_dir,),
        )
    except PolicyDenied:
        return

    with pytest.raises(PolicyDenied):
        await tools.run_shell(policy, "Write-Output 'should not run'", 10.0, 1)

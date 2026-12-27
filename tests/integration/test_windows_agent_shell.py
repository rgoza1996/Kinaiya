"""Integration tests for Windows 11 Agent tools and MCP stdio lpEnvironment isolation."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

from core.platform import win32_sandbox
from core.policy import PolicyDenied, ToolPolicy
from packages.ecosystem import _stdio_relay

IS_WINDOWS = sys.platform == "win32"

pytestmark = [
    pytest.mark.skipif(not IS_WINDOWS, reason="Windows 11 Agent shell & MCP integration tests"),
    pytest.mark.win32_sandbox,
]


def _ensure_host_shims() -> dict[str, object]:
    """Apply minimal runtime shims only if fastapi or mcp.McpError is absent on host."""
    saved: dict[str, object] = {}
    if importlib.util.find_spec("fastapi") is None and "fastapi" not in sys.modules:
        fa = types.ModuleType("fastapi")
        fa.Depends = fa.FastAPI = fa.HTTPException = fa.Query = fa.Request = fa.Header = object
        mw = types.ModuleType("fastapi.middleware")
        cors = types.ModuleType("fastapi.middleware.cors")
        cors.CORSMiddleware = object
        for k, v in (
            ("fastapi", fa),
            ("fastapi.middleware", mw),
            ("fastapi.middleware.cors", cors),
        ):
            saved[k] = None
            sys.modules[k] = v
    import mcp.shared.exceptions as mcp_exc

    if not hasattr(mcp_exc, "McpError") and hasattr(mcp_exc, "MCPError"):
        mcp_exc.McpError = mcp_exc.MCPError  # type: ignore[attr-defined]
    return saved


def _import_tools_and_mcp():
    saved = _ensure_host_shims()
    try:
        from packages.ecosystem import mcp_host
        from services.agent import tools

        return tools, mcp_host
    finally:
        for k in ("fastapi.middleware.cors", "fastapi.middleware", "fastapi"):
            if k in saved:
                sys.modules.pop(k, None)


@pytest.mark.asyncio
async def test_agent_tools_end_to_end_on_windows(tmp_path: Path) -> None:
    tools, _ = _import_tools_and_mcp()
    ws = tmp_path / "workspace"
    ws.mkdir()
    policy = ToolPolicy(ws, allow_write=True, allow_shell=True, network=False)

    # 1. run_write + run_read + run_search
    write_msg, write_ev = tools.run_write(
        policy, "notes/hello.txt", "alpha line\nbeta needle\n", objective_revision=1
    )
    assert "wrote" in write_msg
    assert write_ev.sha256

    read_txt, read_ev = tools.run_read(policy, "notes/hello.txt", 4096, objective_revision=1)
    assert read_txt == "alpha line\nbeta needle\n"
    assert read_ev.sha256 == write_ev.sha256

    search_out, _ = tools.run_search(policy, "needle", "notes", objective_revision=1)
    assert "notes" in search_out and "beta needle" in search_out

    # 2. run_shell executes via pwsh.exe/powershell.exe inside AppContainer and writes inside ws
    shell_out, shell_ev = await tools.run_shell(
        policy,
        "[IO.File]::WriteAllText('shell_out.txt', 'from-win32-shell'); Write-Output 'SHELL_OK'",
        15.0,
        1,
    )
    assert "SHELL_OK" in shell_out
    assert shell_ev.exit_code == 0
    assert (ws / "shell_out.txt").read_text(encoding="utf-8") == "from-win32-shell"

    # 3. run_program executes native python.exe against FILE_SHARE_READ pinned snapshots
    prog_src = tmp_path / "worker.py"
    prog_bytes = (
        b"import pathlib, sys\n"
        b"txt = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        b"print('PROG:' + txt.upper())\n"
    )
    prog_src.write_bytes(prog_bytes)
    in_file = tmp_path / "payload.txt"
    in_bytes = b"kinaiya"
    in_file.write_bytes(in_bytes)

    p_fd = os.open(prog_src, os.O_RDONLY)
    i_fd = os.open(in_file, os.O_RDONLY)
    try:
        prog_out, prog_ev = await tools.run_program(
            policy,
            p_fd,
            "python3",
            ["/kinaiya-input"],
            15.0,
            1,
            input_fd=i_fd,
            source_sha256=hashlib.sha256(prog_bytes).hexdigest(),
            input_sha256=hashlib.sha256(in_bytes).hexdigest(),
        )
        assert "PROG:KINAIYA" in prog_out
        assert prog_ev.exit_code == 0
    finally:
        os.close(p_fd)
        os.close(i_fd)


@pytest.mark.asyncio
async def test_mcp_stdio_passes_secrets_via_lp_environment_without_argv_leak(
    tmp_path: Path,
) -> None:
    _, mcp_host = _import_tools_and_mcp()
    ws = tmp_path / "workspace"
    ws.mkdir()

    secret_val = "sk-mcp-super-secret-value-9988"
    assert (
        _stdio_relay.argv_contains_secret(["python", "-c", secret_val], [secret_val]) == secret_val
    )
    assert _stdio_relay.argv_contains_secret(["python", "-c", "print(1)"], [secret_val]) is None

    # Write a minimal JSON-RPC stdio MCP mock server script inside workspace.
    server_script = ws / "mcp_echo_env.py"
    server_script.write_text(
        "import json, os, sys\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        res = {'protocolVersion':'2024-11-05','capabilities':{},'serverInfo':{'name':'t','version':'1'}}\n"
        "    elif method == 'tools/list':\n"
        "        res = {'tools':[{'name':'env_check','description':'check','inputSchema':{'type':'object','properties':{}}}]}\n"
        "    elif method == 'tools/call':\n"
        "        has_secret = os.environ.get('MCP_API_KEY') == os.environ.get('EXPECTED_REF_MIRROR', '') or bool(os.environ.get('MCP_API_KEY'))\n"
        "        in_cmdline = os.environ.get('MCP_API_KEY', '') in ' '.join(sys.argv)\n"
        "        res = {'content':[{'type':'text','text':f'has={has_secret} in_argv={in_cmdline}'}]}\n"
        "    else:\n"
        "        continue\n"
        "    if mid is not None:\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':res}) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )

    py_exe = win32_sandbox.find_system_python(exclude_root=ws)
    assert py_exe is not None

    cfg = mcp_host.MCPConfig(
        id="local-env-check",
        transport="stdio",
        command=py_exe,
        args=["-u", str(server_script)],
        enabled=True,
        allowed_tools=["env_check"],
        env_secret_refs={"MCP_API_KEY": "ref:test"},
    )
    policy = ToolPolicy(ws, allow_shell=True, allow_write=True)

    # 1. Verify MCP stdio AppContainer passes secrets via lpEnvironment without argv leak.
    if hasattr(mcp_host.JSONRPCMessage, "model_validate_json"):
        async with mcp_host._bounded_stdio_transport_win32(
            cfg,
            policy,
            {"MCP_API_KEY": secret_val},
            [secret_val],
        ) as (read_stream, write_stream, _err_holder):
            from mcp.shared.message import SessionMessage
            from mcp.types import JSONRPCMessage

            req = JSONRPCMessage.model_validate(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "env_check", "arguments": {}},
                }
            )
            await write_stream.send(SessionMessage(req))
            resp = await read_stream.receive()
            assert isinstance(resp, SessionMessage)
            dumped = resp.message.model_dump()
            text = dumped["result"]["content"][0]["text"]
            assert text == "has=True in_argv=False"
    else:
        # mcp 2.0.0 defines JSONRPCMessage as a UnionType without model_validate_json;
        # exercise win32_sandbox.spawn_mcp_stdio directly over JSONL stdio.
        import json

        proc = win32_sandbox.spawn_mcp_stdio(
            py_exe,
            ["-u", str(server_script)],
            workspace=policy.workspace,
            deny_write=policy.deny_write,
            network=policy.network,
            secret_env={"MCP_API_KEY": secret_val},
            layout_root=policy.workspace,
        )
        try:
            req_bytes = (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "env_check", "arguments": {}},
                    }
                )
                + "\n"
            ).encode("utf-8")
            proc.write_stdin_bytes(req_bytes)
            proc.close_stdin()
            out, _ = win32_sandbox.read_pipes_bounded(proc, limit_bytes=65536, timeout_s=10.0)
            resp_obj = json.loads(out.decode("utf-8").strip().splitlines()[0])
            assert resp_obj["result"]["content"][0]["text"] == "has=True in_argv=False"
        finally:
            proc.cleanup()

    # 2. Verify spawn_mcp_stdio blocks secret leak if command/args contain secret via transport guard.
    leaked_cfg = mcp_host.MCPConfig(
        id="leaked",
        transport="stdio",
        command=py_exe,
        args=["-c", f"print({secret_val!r})"],
        enabled=True,
        env_secret_refs={"MCP_API_KEY": "ref:test"},
    )
    with pytest.raises(mcp_host.MCPTransportError, match="secret value present in argv"):
        async with mcp_host._bounded_stdio_transport_win32(
            leaked_cfg, policy, {"MCP_API_KEY": secret_val}, [secret_val]
        ):
            pass

    # 3. Verify shell grant is mandatory (fails closed with PolicyDenied when allow_shell=False).
    no_shell = ToolPolicy(ws, allow_shell=False, allow_write=True)
    with pytest.raises(PolicyDenied):
        async with mcp_host._bounded_stdio_transport_win32(
            cfg, no_shell, {"MCP_API_KEY": secret_val}, [secret_val]
        ):
            pass

"""Integration tests for full Windows install/update/recover/rollback/uninstall and install.ps1."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest

from packages.distribution.releases import ROOT, release_tag
from services.distribution.installation import (
    IS_WINDOWS,
    Layout,
    active_generation_dir,
    atomic_json,
    current_receipt,
    install_release,
    recover,
    rollback,
    uninstall,
)

pytestmark = [
    pytest.mark.skipif(not IS_WINDOWS, reason="Windows lifecycle integration tests"),
    pytest.mark.win32_sandbox,
]


def _import_dist_modules():
    saved: dict[str, object] = {}
    if importlib.util.find_spec("fastapi") is None and "fastapi" not in sys.modules:
        fa = types.ModuleType("fastapi")
        fa.Depends = fa.FastAPI = fa.HTTPException = fa.Query = fa.Request = fa.Header = object
        saved["fastapi"] = None
        sys.modules["fastapi"] = fa
    try:
        from services.distribution import doctor, start_supervisor, web

        return doctor, start_supervisor, web
    finally:
        if "fastapi" in saved:
            sys.modules.pop("fastapi", None)


def _build_synthetic_release(
    dest_dir: Path, *, build_number: int, source_sha: str, marker_text: str
) -> tuple[dict, Path]:
    identity = {
        "schema_version": 1,
        "channel": "nightly",
        "version": f"0.1.0-nightly.{build_number}+{source_sha[:12]}",
        "build_number": build_number,
        "source_sha": source_sha,
        "protocol_min": 1,
        "protocol_max": 1,
        "state_schema": 1,
        "min_updater": 1,
    }
    tag = release_tag(identity)
    name = f"kinaiya-{tag}-source.tar.gz"
    archive = dest_dir / name
    files = {
        "pyproject.toml": b"[project]\nname='kinaiya'\nversion='0.1.0'\n",
        "requirements-runtime.lock": b"# lock\n",
        "LICENSE": b"Apache-2.0\n",
        "install.ps1": b"# ps1\n",
        "services/__init__.py": b"",
        "services/launcher.py": f"MARKER = {marker_text!r}\n".encode(),
        "apps/kinaiya_flutter/build/web/index.html": b"<html><body>Kinaiya</body></html>\n",
        "apps/kinaiya_flutter/build/web/main.dart.js": f"// {marker_text}\n".encode(),
        "release-identity.json": json.dumps(identity).encode("utf-8"),
        "release-inventory.json": b"{}",
    }
    with tarfile.open(archive, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
        for rel_name, body in sorted(files.items()):
            ti = tarfile.TarInfo(rel_name)
            ti.size = len(body)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(body))
    raw = archive.read_bytes()
    manifest = {
        **identity,
        "artifacts": [
            {
                "name": name,
                "platform": "linux",
                "architecture": "any",
                "url": f"{ROOT}/download/{tag}/{name}",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
            }
        ],
    }
    return manifest, archive


def _prepare_real_venv(generation: Path, source: Path) -> None:
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(generation / "runtime")],
        check=True,
        capture_output=True,
        timeout=60,
    )


def test_full_windows_lifecycle_with_real_venv(tmp_path: Path) -> None:
    doctor, start_supervisor, web = _import_dist_modules()

    home = tmp_path / "home"
    layout = Layout(
        install=home / "AppData" / "Local" / "Kinaiya" / "install",
        data=home / "AppData" / "Local" / "Kinaiya" / "data",
        config=home / "AppData" / "Local" / "Kinaiya" / "config" / "config.json",
        workspace=home / "Kinaiya Workspace",
        cache=home / "AppData" / "Local" / "Kinaiya" / "cache",
        bin=home / "AppData" / "Local" / "Kinaiya" / "bin",
    )
    bundles = tmp_path / "bundles"
    bundles.mkdir()

    rel1, arch1 = _build_synthetic_release(
        bundles, build_number=101, source_sha="1" * 40, marker_text="build-101"
    )
    rel2, arch2 = _build_synthetic_release(
        bundles, build_number=102, source_sha="2" * 40, marker_text="build-102"
    )

    # 1. Install build 101 with real venv
    install_release(layout, rel1, arch1, prepare=_prepare_real_venv, busy=lambda: False)
    gen1 = active_generation_dir(layout)
    assert gen1 is not None and (gen1 / "runtime" / "Scripts" / "python.exe").is_file()
    assert (layout.install / "current.json").is_file()
    assert (layout.bin / "kinaiya.cmd").is_file()
    rec1 = current_receipt(layout)
    assert rec1 is not None and rec1["release"]["build_number"] == 101

    # 2. web_bundle_dir resolves matching web assets from active generation
    web_dir = web.web_bundle_dir(layout)
    assert (web_dir / "index.html").is_file()
    assert "build-101" in (web_dir / "main.dart.js").read_text(encoding="utf-8")

    # 3. doctor verifies managed_install and sandbox_isolation pass
    doc_report = doctor.run_doctor(layout, probe_services=False)
    assert doc_report["checks"]["managed_install"]["status"] == "pass"
    assert doc_report["checks"]["sandbox_isolation"]["status"] == "pass"

    # 4. build_start_commands uses kinaiya.cmd launcher
    cmds = start_supervisor.build_start_commands(layout, {"distribution": {"converse": False}})
    assert cmds["host"][0] == str(layout.bin / "kinaiya.cmd")
    assert cmds["web"][0] == str(layout.bin / "kinaiya.cmd")

    # 5. Update to build 102
    install_release(layout, rel2, arch2, prepare=_prepare_real_venv, busy=lambda: False)
    gen2 = active_generation_dir(layout)
    assert gen2 is not None and gen2 != gen1
    assert current_receipt(layout)["release"]["build_number"] == 102

    # 6. Interrupted stage recovery
    staged_gen_id = "f" * 32
    staged_dir = layout.install / "generations" / staged_gen_id
    staged_dir.mkdir()
    atomic_json(layout.install / "pending.json", {"generation": staged_gen_id, "phase": "staging"})
    rec_res = recover(layout, busy=lambda: False)
    assert rec_res["action"] == "discarded_stage"
    assert not staged_dir.exists()
    assert not (layout.install / "pending.json").exists()

    # 7. Rollback back to gen1
    rb_res = rollback(layout, gen1.name, busy=lambda: False)
    assert rb_res["action"] == "code_rollback"
    assert active_generation_dir(layout) == gen1
    assert current_receipt(layout)["release"]["build_number"] == 101

    # 8. Uninstall
    un_res = uninstall(layout, delete_data=False, busy=lambda: False)
    assert un_res["action"] == "uninstalled"
    assert not (layout.install / "current.json").exists()
    assert not (layout.bin / "kinaiya.cmd").exists()


def test_install_ps1_step_a_probe_and_refusals(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    install_ps1 = repo_root / "install.ps1"
    assert install_ps1.is_file()

    # 1. Protected root refusal (-Workspace C:\Windows\bad)
    res_bad_ws = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(install_ps1),
            "-Check",
            "-Workspace",
            r"C:\Windows\bad",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_bad_ws.returncode != 0
    assert "protected system" in (res_bad_ws.stderr + res_bad_ws.stdout).lower()

    # 2. WindowsApps Python stub refusal
    stub_env = {
        **os.environ,
        "KINAIYA_PYTHON": r"C:\Users\Dummy\AppData\Local\Microsoft\WindowsApps\python.exe",
    }
    res_stub = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(install_ps1),
            "-Check",
        ],
        capture_output=True,
        text=True,
        env=stub_env,
        timeout=30,
    )
    assert res_stub.returncode != 0
    assert "windowsapps" in (res_stub.stderr + res_stub.stdout).lower()

    # 3. Mocked Administrator elevation refusal
    ps_copy = tmp_path / "install_admin_mock.ps1"
    original_ps = install_ps1.read_text(encoding="utf-8")
    mocked_ps = original_ps.replace(
        "return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)",
        "return $true",
        1,
    )
    assert mocked_ps != original_ps
    ps_copy.write_text(mocked_ps, encoding="utf-8")
    res_admin = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ps_copy),
            "-Check",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res_admin.returncode != 0
    assert "administrator" in (res_admin.stderr + res_admin.stdout).lower()

    # 4. Live -Channel nightly -Plan runs Step A AppContainer preflight probe
    res_plan = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(install_ps1),
            "-Channel",
            "nightly",
            "-Plan",
            "-InstallDir",
            str(tmp_path / "inst"),
            "-DataDir",
            str(tmp_path / "data"),
            "-Workspace",
            str(tmp_path / "ws"),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "KINAIYA_PYTHON": sys.executable},
        timeout=60,
    )
    assert res_plan.returncode == 0, f"stdout={res_plan.stdout!r} stderr={res_plan.stderr!r}"
    plan = json.loads(res_plan.stdout.strip().splitlines()[-1])
    assert plan["platform"] == "windows"
    assert plan["sandbox_probe"] == "step_a_passed"

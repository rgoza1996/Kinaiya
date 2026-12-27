"""Integration tests for native Windows 11 kinaiya-setup.exe & kinaiya-desktop.exe (SPEC §2, §3, §6)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

from core.platform.security import verify_owner_only
from packages.distribution.releases import ROOT, release_tag
from services.distribution.credentials import LocalCredentialsStore, default_providers_env_path
from services.distribution.installation import (
    IS_WINDOWS,
    Layout,
    active_generation_dir,
    current_receipt,
    ports_busy,
)

pytestmark = [
    pytest.mark.skipif(not IS_WINDOWS, reason="Windows 11 native setup integration tests"),
    pytest.mark.win32_sandbox,
]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_pe_exe(machine: int = 0x8664, extra: bytes = b"") -> bytes:
    buf = bytearray(0xA0)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 0x84, machine)
    return bytes(buf) + extra


def _find_or_build_native_setup(build_dir: Path) -> tuple[Path, Path]:
    """Locate prebuilt native setup binaries (CI) or build native/windows into build_dir."""
    env_setup = os.environ.get("KINAIYA_SETUP_EXE", "").strip()
    if env_setup:
        setup_path = Path(env_setup)
        launcher_path = setup_path.with_name("kinaiya-desktop.exe")
        if setup_path.is_file() and launcher_path.is_file():
            return setup_path, launcher_path

    for candidate_dir in (
        REPO_ROOT / "build-win-setup" / "Release",
        REPO_ROOT / "build-win-setup",
    ):
        setup_path = candidate_dir / "kinaiya-setup.exe"
        launcher_path = candidate_dir / "kinaiya-desktop.exe"
        if setup_path.is_file() and launcher_path.is_file():
            return setup_path, launcher_path

    native_src = REPO_ROOT / "native" / "windows"
    assert native_src.is_dir(), f"Missing native/windows source directory at {native_src}"

    cfg_res = subprocess.run(
        ["cmake", "-S", str(native_src), "-B", str(build_dir), "-DCMAKE_BUILD_TYPE=Release"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert cfg_res.returncode == 0, f"cmake configure failed:\n{cfg_res.stdout}\n{cfg_res.stderr}"

    bld_res = subprocess.run(
        ["cmake", "--build", str(build_dir), "--config", "Release"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert bld_res.returncode == 0, f"cmake build failed:\n{bld_res.stdout}\n{bld_res.stderr}"

    ctest_res = subprocess.run(
        ["ctest", "--test-dir", str(build_dir), "-C", "Release", "--output-on-failure"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ctest_res.returncode == 0, f"ctest failed:\n{ctest_res.stdout}\n{ctest_res.stderr}"

    for candidate_dir in (build_dir / "Release", build_dir):
        setup_path = candidate_dir / "kinaiya-setup.exe"
        launcher_path = candidate_dir / "kinaiya-desktop.exe"
        if setup_path.is_file() and launcher_path.is_file():
            return setup_path, launcher_path

    raise AssertionError(f"Built native/windows in {build_dir}, but binaries were not found")


def _build_offline_windows_bundle(
    bundle_dir: Path,
    setup_exe: Path,
    *,
    build_number: int = 401,
    source_sha: str = "4" * 40,
) -> dict[str, Any]:
    """Create a complete offline release bundle containing current checkout source + Windows assets."""
    bundle_dir.mkdir(parents=True, exist_ok=True)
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

    files: dict[str, tuple[bytes, int]] = {}
    for rel in ("pyproject.toml", "requirements-runtime.lock", "LICENSE", "install.ps1"):
        p = REPO_ROOT / rel
        if p.is_file():
            files[rel] = (p.read_bytes(), 0o644)
    for root_name in ("core", "services", "packages", "harnesses"):
        root_path = REPO_ROOT / root_name
        if not root_path.is_dir():
            continue
        for item in sorted(root_path.rglob("*")):
            if item.is_symlink() or item.is_dir():
                continue
            if "__pycache__" in item.parts or any(part.startswith(".") for part in item.parts):
                continue
            if item.suffix not in {".py", ".json", ".txt", ".patch", ".mjs"}:
                continue
            rel = item.relative_to(REPO_ROOT).as_posix()
            files[rel] = (item.read_bytes(), 0o644)

    inventory = {
        "source_sha": source_sha,
        "runtime_lock": {
            "name": "requirements-runtime.lock",
            "sha256": hashlib.sha256(files["requirements-runtime.lock"][0]).hexdigest(),
        },
        "files": [
            {"name": name, "sha256": hashlib.sha256(body).hexdigest(), "mode": mode}
            for name, (body, mode) in sorted(files.items())
        ],
    }
    files["release-inventory.json"] = (
        (json.dumps(inventory, sort_keys=True, indent=2) + "\n").encode("utf-8"),
        0o644,
    )
    files["release-identity.json"] = (
        (json.dumps(identity, sort_keys=True, indent=2) + "\n").encode("utf-8"),
        0o644,
    )

    source_name = f"kinaiya-{tag}-source.tar.gz"
    source_path = bundle_dir / source_name
    with tarfile.open(source_path, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
        for name, (body, mode) in sorted(files.items()):
            ti = tarfile.TarInfo(name)
            ti.size = len(body)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(body))

    setup_name = f"kinaiya-{tag}-windows-x86_64-setup.exe"
    setup_dest = bundle_dir / setup_name
    shutil.copy2(setup_exe, setup_dest)

    desktop_name = f"kinaiya-{tag}-windows-x86_64-desktop.zip"
    desktop_dest = bundle_dir / desktop_name
    desktop_launcher = setup_exe.with_name("kinaiya-desktop.exe")
    desktop_entries = {
        "kinaiya_flutter.exe": _make_pe_exe(0x8664, b"kinaiya-flutter-fixture"),
        "kinaiya-desktop.exe": (
            desktop_launcher.read_bytes()
            if desktop_launcher.is_file()
            else _make_pe_exe(0x8664, b"kinaiya-desktop-fixture")
        ),
        "flutter_windows.dll": _make_pe_exe(0x8664, b"flutter-windows-dll"),
        "data/icudtl.dat": b"ICU_DATA",
        "data/app.so": b"APP_AOT",
        "data/flutter_assets/AssetManifest.json": b"{}",
        "release-identity.json": json.dumps(identity, sort_keys=True, indent=2).encode("utf-8"),
    }
    with zipfile.ZipFile(desktop_dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, body in sorted(desktop_entries.items()):
            zi = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            zf.writestr(zi, body)

    manifest = {
        **identity,
        "artifacts": [
            {
                "name": source_name,
                "platform": "linux",
                "architecture": "any",
                "role": "source",
                "url": f"{ROOT}/download/{tag}/{source_name}",
                "sha256": hashlib.sha256(source_path.read_bytes()).hexdigest(),
                "size": source_path.stat().st_size,
            },
            {
                "name": setup_name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "setup",
                "url": f"{ROOT}/download/{tag}/{setup_name}",
                "sha256": hashlib.sha256(setup_dest.read_bytes()).hexdigest(),
                "size": setup_dest.stat().st_size,
            },
            {
                "name": desktop_name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "desktop",
                "url": f"{ROOT}/download/{tag}/{desktop_name}",
                "sha256": hashlib.sha256(desktop_dest.read_bytes()).hexdigest(),
                "size": desktop_dest.stat().st_size,
            },
        ],
    }
    (bundle_dir / "release-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def _make_test_layout(tmp_path: Path) -> Layout:
    base = tmp_path / "Kinaiya"
    return Layout(
        install=base / "install",
        data=base / "data",
        config=base / "config" / "config.json",
        workspace=tmp_path / "Kinaiya Workspace",
        cache=base / "cache",
        bin=base / "bin",
    )


def test_native_setup_check_plan_and_security_refusals(tmp_path: Path) -> None:
    setup_exe, _ = _find_or_build_native_setup(tmp_path / "build-win-setup")
    layout = _make_test_layout(tmp_path)
    check_bundle = tmp_path / "check-bundle"
    _build_offline_windows_bundle(check_bundle, setup_exe, build_number=399)

    # 1. --check runs Step A AppContainer preflight + Python discovery against offline bundle
    chk = subprocess.run(
        [
            str(setup_exe),
            "--check",
            "--bundle",
            str(check_bundle),
            "--channel",
            "nightly",
            "--install-dir",
            str(layout.install),
            "--data-dir",
            str(layout.data),
            "--workspace",
            str(layout.workspace),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert chk.returncode == 0, f"stdout={chk.stdout!r}\nstderr={chk.stderr!r}"
    chk_json = json.loads(chk.stdout.strip().splitlines()[-1])
    assert chk_json["ok"] is True
    assert chk_json["platform"] == "windows"
    assert chk_json["windows_build"] >= 22000

    # 2. Protected system root refusal
    bad_ws = subprocess.run(
        [
            str(setup_exe),
            "--check",
            "--workspace",
            r"C:\Windows\kinaiya-forbidden",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_ws.returncode != 0

    # 3. WindowsApps Python stub refusal
    bad_py = subprocess.run(
        [
            str(setup_exe),
            "--check",
            "--python",
            r"C:\Users\Dummy\AppData\Local\Microsoft\WindowsApps\python.exe",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_py.returncode != 0

    # 4. Reparse point / junction refusal on install directory
    outside = tmp_path / "outside-target"
    outside.mkdir()
    junction_install = tmp_path / "junction-install"
    mk_res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction_install), str(outside)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert mk_res.returncode == 0, mk_res.stderr
    bad_junction = subprocess.run(
        [
            str(setup_exe),
            "--check",
            "--install-dir",
            str(junction_install),
            "--data-dir",
            str(layout.data),
            "--workspace",
            str(layout.workspace),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bad_junction.returncode != 0

    # 5. Tampered bundle archive digest refused before any current.json mutation
    bundle = tmp_path / "tampered-bundle"
    manifest = _build_offline_windows_bundle(bundle, setup_exe, build_number=400)
    src_tar = bundle / manifest["artifacts"][0]["name"]
    raw = src_tar.read_bytes()
    src_tar.write_bytes(raw[:-1] + bytes([raw[-1] ^ 0xFF]))

    tamper_res = subprocess.run(
        [
            str(setup_exe),
            "--bundle",
            str(bundle),
            "--channel",
            "nightly",
            "--install-dir",
            str(layout.install),
            "--data-dir",
            str(layout.data),
            "--workspace",
            str(layout.workspace),
            "--yes",
            "--no-wizard",
            "--no-shell-integration",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert tamper_res.returncode != 0
    assert not (layout.install / "current.json").exists()
    assert not (layout.install / "pending.json").exists()


def test_native_setup_end_to_end_bundle_wizard_doctor_and_uninstall(tmp_path: Path) -> None:
    if ports_busy():
        pytest.skip("Host ports 8760-8765 are already bound by an external process")
    setup_exe, _ = _find_or_build_native_setup(tmp_path / "build-win-setup")
    layout = _make_test_layout(tmp_path)
    bundle = tmp_path / "offline-bundle"
    _build_offline_windows_bundle(bundle, setup_exe, build_number=402)

    # 1. --plan against offline bundle succeeds without mutating state
    plan_res = subprocess.run(
        [
            str(setup_exe),
            "--plan",
            "--bundle",
            str(bundle),
            "--channel",
            "nightly",
            "--install-dir",
            str(layout.install),
            "--data-dir",
            str(layout.data),
            "--workspace",
            str(layout.workspace),
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert plan_res.returncode == 0, f"stdout={plan_res.stdout!r}\nstderr={plan_res.stderr!r}"
    assert not (layout.install / "current.json").exists()

    # 2. Offline bundle install (--yes --no-wizard --no-shell-integration --json)
    inst_res = subprocess.run(
        [
            str(setup_exe),
            "--bundle",
            str(bundle),
            "--channel",
            "nightly",
            "--install-dir",
            str(layout.install),
            "--data-dir",
            str(layout.data),
            "--workspace",
            str(layout.workspace),
            "--yes",
            "--no-wizard",
            "--no-shell-integration",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert inst_res.returncode == 0, f"stdout={inst_res.stdout!r}\nstderr={inst_res.stderr!r}"
    inst_json = json.loads(inst_res.stdout.strip().splitlines()[-1])
    assert inst_json["ok"] is True

    # Verify generation layout, desktop binaries, setup/launcher binaries, and no shell pollution
    assert (layout.install / "current.json").is_file()
    assert not (layout.install / "shell-integration.json").exists()
    assert (layout.install / "kinaiya-setup.exe").is_file()
    assert (layout.bin / "kinaiya-desktop.exe").is_file()
    assert (layout.bin / "kinaiya.cmd").is_file()

    gen_dir = active_generation_dir(layout)
    assert gen_dir is not None
    assert (gen_dir / "runtime" / "Scripts" / "python.exe").is_file()
    assert (gen_dir / "desktop" / "kinaiya_flutter.exe").is_file()
    assert (gen_dir / "desktop" / "flutter_windows.dll").is_file()
    assert (gen_dir / "desktop" / "data" / "icudtl.dat").is_file()
    assert (gen_dir / "desktop" / "data" / "app.so").is_file()
    receipt = current_receipt(layout)
    assert receipt is not None
    assert receipt["release"]["build_number"] == 402
    assert "setup_sha256" in receipt

    # 3. Wizard commit via --wizard-config-stdin with masked secret hygiene + ACL verification
    secret = "sk-synthetic-native-setup-wizard-9999"
    wizard_payload = {
        "topology": {"agent": True, "converse": False, "decisions": False},
        "agent": {
            "adapter": "meta",
            "endpoint": "https://api.muse.kinaiya.io/v1",
            "model": "muse-native-v1",
            "allow_cloud": True,
            "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
        },
        "credential_action": {
            "action": "set",
            "profile_id": "p01",
            "endpoint": "https://api.muse.kinaiya.io/v1",
            "api_key": secret,
            "name": "Meta / Muse Cloud",
        },
        "allow_existing": False,
    }
    wiz_res = subprocess.run(
        [
            str(setup_exe),
            "--install-dir",
            str(layout.install),
            "--wizard-config-stdin",
            "--json",
        ],
        input=json.dumps(wizard_payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert wiz_res.returncode == 0, f"stdout={wiz_res.stdout!r}\nstderr={wiz_res.stderr!r}"
    assert secret not in wiz_res.stdout
    assert secret not in wiz_res.stderr
    wiz_json = json.loads(wiz_res.stdout.strip().splitlines()[-1])
    assert wiz_json["ok"] is True

    # Verify owner-only SE_DACL_PROTECTED ACLs and secret isolation
    assert secret not in layout.config.read_text(encoding="utf-8")
    verify_owner_only(layout.config, label="config.json")
    verify_owner_only(layout.data / "service-tokens.json", label="service-tokens.json")
    env_path = default_providers_env_path(layout)
    verify_owner_only(env_path, label="providers.env")
    assert LocalCredentialsStore(env_path).get_api_key("p01") == secret

    # 4. Invalid wizard topology (converse=true, decisions=false) must fail closed
    bad_wiz = subprocess.run(
        [
            str(setup_exe),
            "--install-dir",
            str(layout.install),
            "--wizard-config-stdin",
            "--json",
        ],
        input=json.dumps(
            {
                "topology": {"agent": True, "converse": True, "decisions": False},
                "agent": {
                    "adapter": "lmstudio",
                    "endpoint": "http://127.0.0.1:1234",
                    "model": "qwen",
                    "allow_cloud": False,
                },
                "allow_existing": True,
            }
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert bad_wiz.returncode != 0

    # 5. Maintenance --doctor passes managed_install & sandbox_isolation
    doc_res = subprocess.run(
        [str(setup_exe), "--install-dir", str(layout.install), "--doctor", "--json"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert doc_res.returncode == 0, f"stdout={doc_res.stdout!r}\nstderr={doc_res.stderr!r}"
    assert secret not in doc_res.stdout
    doc_json = json.loads(doc_res.stdout.strip().splitlines()[-1])
    assert doc_json["ok"] is True
    assert doc_json["report"]["checks"]["managed_install"]["status"] == "pass"
    assert doc_json["report"]["checks"]["sandbox_isolation"]["status"] == "pass"

    # 6. Maintenance --uninstall cleanly removes generations & current.json while keeping data
    un_res = subprocess.run(
        [
            str(setup_exe),
            "--install-dir",
            str(layout.install),
            "--uninstall",
            "--yes",
            "--no-shell-integration",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert un_res.returncode == 0, f"stdout={un_res.stdout!r}\nstderr={un_res.stderr!r}"
    assert not (layout.install / "current.json").exists()
    assert not (layout.bin / "kinaiya.cmd").exists()
    assert layout.config.is_file()
    assert layout.data.is_dir()


def test_native_setup_wizard_config_stdin_and_doctor_with_staged_layout(tmp_path: Path) -> None:
    """Verify kinaiya-setup.exe --wizard-config-stdin and --doctor on a staged layout."""
    from services.distribution.installation import install_release

    setup_exe, _ = _find_or_build_native_setup(tmp_path / "build-win-setup")
    layout = _make_test_layout(tmp_path)
    bundle = tmp_path / "staged-bundle"
    manifest = _build_offline_windows_bundle(bundle, setup_exe, build_number=403)
    src_archive = bundle / manifest["artifacts"][0]["name"]

    def _venv_only(generation: Path, _source: Path) -> None:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "venv",
                "--system-site-packages",
                "--without-pip",
                str(generation / "runtime"),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )

    install_release(layout, manifest, src_archive, prepare=_venv_only, busy=lambda: False)

    secret = "sk-synthetic-native-setup-wizard-staged-7777"
    wizard_payload = {
        "topology": {"agent": True, "converse": False, "decisions": False},
        "agent": {
            "adapter": "meta",
            "endpoint": "https://api.muse.kinaiya.io/v1",
            "model": "muse-staged-v1",
            "allow_cloud": True,
            "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
        },
        "credential_action": {
            "action": "set",
            "profile_id": "p01",
            "endpoint": "https://api.muse.kinaiya.io/v1",
            "api_key": secret,
            "name": "Meta / Muse Cloud",
        },
        "allow_existing": False,
    }
    wiz_res = subprocess.run(
        [
            str(setup_exe),
            "--install-dir",
            str(layout.install),
            "--wizard-config-stdin",
            "--json",
        ],
        input=json.dumps(wizard_payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert wiz_res.returncode == 0, f"stdout={wiz_res.stdout!r}\nstderr={wiz_res.stderr!r}"
    assert secret not in wiz_res.stdout
    assert secret not in wiz_res.stderr
    assert json.loads(wiz_res.stdout.strip().splitlines()[-1])["ok"] is True

    assert secret not in layout.config.read_text(encoding="utf-8")
    verify_owner_only(layout.config, label="config.json")
    verify_owner_only(layout.data / "service-tokens.json", label="service-tokens.json")
    env_path = default_providers_env_path(layout)
    verify_owner_only(env_path, label="providers.env")
    assert LocalCredentialsStore(env_path).get_api_key("p01") == secret

    doc_res = subprocess.run(
        [str(setup_exe), "--install-dir", str(layout.install), "--doctor", "--json"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert doc_res.returncode == 0, f"stdout={doc_res.stdout!r}\nstderr={doc_res.stderr!r}"
    assert secret not in doc_res.stdout
    doc_json = json.loads(doc_res.stdout.strip().splitlines()[-1])
    assert doc_json["ok"] is True
    assert doc_json["report"]["checks"]["managed_install"]["status"] == "pass"
    assert doc_json["report"]["checks"]["sandbox_isolation"]["status"] == "pass"


def test_native_setup_installed_exe_recover_and_rollback(tmp_path: Path) -> None:
    """Verify install/kinaiya-setup.exe handles --recover and --rollback <gen1> (grandparent-PID fix)."""
    from services.distribution.installation import stage_runtime

    setup_exe, desktop_exe = _find_or_build_native_setup(tmp_path / "build-win-setup")
    layout = _make_test_layout(tmp_path)

    b1_dir = tmp_path / "bundle-411"
    b2_dir = tmp_path / "bundle-412"
    m1 = _build_offline_windows_bundle(b1_dir, setup_exe, build_number=411, source_sha="5" * 40)
    m2 = _build_offline_windows_bundle(b2_dir, setup_exe, build_number=412, source_sha="6" * 40)

    def _venv_only(generation: Path, _source: Path) -> None:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "venv",
                "--system-site-packages",
                "--without-pip",
                str(generation / "runtime"),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )

    res1 = stage_runtime(
        layout,
        m1,
        archive=b1_dir / m1["artifacts"][0]["name"],
        desktop_zip=b1_dir / m1["artifacts"][2]["name"],
        setup_exe=b1_dir / m1["artifacts"][1]["name"],
        desktop_launcher_exe=desktop_exe,
        prepare=_venv_only,
        busy=lambda: False,
    )
    gen1_id = res1["generation"]

    res2 = stage_runtime(
        layout,
        m2,
        archive=b2_dir / m2["artifacts"][0]["name"],
        desktop_zip=b2_dir / m2["artifacts"][2]["name"],
        setup_exe=b2_dir / m2["artifacts"][1]["name"],
        desktop_launcher_exe=desktop_exe,
        prepare=_venv_only,
        busy=lambda: False,
    )
    gen2_id = res2["generation"]
    assert gen2_id != gen1_id

    installed_setup = layout.install / "kinaiya-setup.exe"
    assert installed_setup.is_file()

    # --recover from install/kinaiya-setup.exe succeeds cleanly
    rec_res = subprocess.run(
        [str(installed_setup), "--install-dir", str(layout.install), "--recover", "--json"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert rec_res.returncode == 0, f"stdout={rec_res.stdout!r}\nstderr={rec_res.stderr!r}"
    rec_json = json.loads(rec_res.stdout.strip().splitlines()[-1])
    assert rec_json["ok"] is True

    # --rollback <gen1_id> from install/kinaiya-setup.exe succeeds (grandparent-PID resolved cleanly)
    rb_res = subprocess.run(
        [
            str(installed_setup),
            "--install-dir",
            str(layout.install),
            "--rollback",
            gen1_id,
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert rb_res.returncode == 0, f"stdout={rb_res.stdout!r}\nstderr={rb_res.stderr!r}"
    rb_json = json.loads(rb_res.stdout.strip().splitlines()[-1])
    assert rb_json["ok"] is True
    assert rb_json["result"]["action"] == "code_rollback"
    assert rb_json["result"]["generation"] == gen1_id

    active = active_generation_dir(layout)
    assert active is not None and active.name == gen1_id
    receipt = current_receipt(layout)
    assert receipt is not None
    assert receipt["release"]["build_number"] == 411
    assert receipt["setup_sha256"] == hashlib.sha256(installed_setup.read_bytes()).hexdigest()

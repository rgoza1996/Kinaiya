"""Gate 2 Challenger Shard 1 adversarial & regression tests for native Windows setup, archive, preflight & shell boundaries."""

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

from core.platform.security import ensure_owner_dir, harden_owner_only
from packages.distribution.releases import ROOT, ReleaseError, release_tag
from scripts.build_release import _read_and_validate_desktop_zip
from services.distribution.installation import (
    IS_WINDOWS,
    InstallError,
    Layout,
    active_generation_dir,
    install_release,
    unpack_desktop,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_PATH = REPO_ROOT / "services" / "distribution" / "setup_bridge.py"

pytestmark = [
    pytest.mark.skipif(not IS_WINDOWS, reason="Windows 11 native setup challenger tests"),
    pytest.mark.win32_sandbox,
]


def _make_pe_exe(machine: int = 0x8664, extra: bytes = b"") -> bytes:
    buf = bytearray(0xA0)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 0x84, machine)
    return bytes(buf) + extra


def _build_native_setup_release(build_dir: Path) -> tuple[Path, Path]:
    env_setup = os.environ.get("KINAIYA_SETUP_EXE", "").strip()
    if env_setup:
        setup_path = Path(env_setup)
        launcher_path = setup_path.with_name("kinaiya-desktop.exe")
        if setup_path.is_file() and launcher_path.is_file():
            return setup_path, launcher_path

    native_src = REPO_ROOT / "native" / "windows"
    cfg = subprocess.run(
        ["cmake", "-S", str(native_src), "-B", str(build_dir), "-DCMAKE_BUILD_TYPE=Release"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert cfg.returncode == 0, cfg.stderr
    bld = subprocess.run(
        [
            "cmake",
            "--build",
            str(build_dir),
            "--config",
            "Release",
            "--target",
            "kinaiya_setup",
            "kinaiya_desktop",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert bld.returncode == 0, bld.stderr
    for d in (build_dir / "Release", build_dir):
        setup_bin, launcher_bin = d / "kinaiya-setup.exe", d / "kinaiya-desktop.exe"
        if setup_bin.is_file() and launcher_bin.is_file():
            return setup_bin, launcher_bin
    raise AssertionError("Native setup binaries missing after build")


def _stage_minimal_install(
    base: Path,
    setup_exe: Path,
    desktop_exe: Path,
    *,
    build_number: int = 801,
) -> Layout:
    layout = Layout(
        install=base / "install",
        data=base / "data",
        config=base / "config" / "config.json",
        workspace=base / "workspace",
        cache=base / "cache",
        bin=base / "bin",
    )
    bundle = base / "bundle"
    bundle.mkdir(parents=True, exist_ok=True)
    sha = "8" * 40
    identity = {
        "schema_version": 1,
        "channel": "nightly",
        "version": f"0.1.0-nightly.{build_number}+{sha[:12]}",
        "build_number": build_number,
        "source_sha": sha,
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
        rp = REPO_ROOT / root_name
        if not rp.is_dir():
            continue
        for item in sorted(rp.rglob("*")):
            if item.is_symlink() or item.is_dir():
                continue
            if "__pycache__" in item.parts or any(part.startswith(".") for part in item.parts):
                continue
            if item.suffix not in {".py", ".json", ".txt", ".patch", ".mjs"}:
                continue
            files[item.relative_to(REPO_ROOT).as_posix()] = (item.read_bytes(), 0o644)

    inv = {
        "source_sha": sha,
        "runtime_lock": {
            "name": "requirements-runtime.lock",
            "sha256": hashlib.sha256(files["requirements-runtime.lock"][0]).hexdigest(),
        },
        "files": [
            {"name": k, "sha256": hashlib.sha256(b).hexdigest(), "mode": m}
            for k, (b, m) in sorted(files.items())
        ],
    }
    files["release-inventory.json"] = (
        (json.dumps(inv, sort_keys=True, indent=2) + "\n").encode("utf-8"),
        0o644,
    )
    files["release-identity.json"] = (
        (json.dumps(identity, sort_keys=True, indent=2) + "\n").encode("utf-8"),
        0o644,
    )

    src_name = f"kinaiya-{tag}-source.tar.gz"
    src_path = bundle / src_name
    with tarfile.open(src_path, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
        for k, (body, mode) in sorted(files.items()):
            ti = tarfile.TarInfo(k)
            ti.size = len(body)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(body))

    setup_dest = bundle / f"kinaiya-{tag}-windows-x86_64-setup.exe"
    shutil.copy2(setup_exe, setup_dest)

    manifest = {
        **identity,
        "artifacts": [
            {
                "name": src_name,
                "platform": "linux",
                "architecture": "any",
                "role": "source",
                "url": f"{ROOT}/download/{tag}/{src_name}",
                "sha256": hashlib.sha256(src_path.read_bytes()).hexdigest(),
                "size": src_path.stat().st_size,
            },
            {
                "name": setup_dest.name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "setup",
                "url": f"{ROOT}/download/{tag}/{setup_dest.name}",
                "sha256": hashlib.sha256(setup_dest.read_bytes()).hexdigest(),
                "size": setup_dest.stat().st_size,
            },
        ],
    }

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

    install_release(
        layout,
        manifest,
        src_path,
        prepare=_venv_only,
        busy=lambda: False,
        setup_exe=setup_dest,
        desktop_launcher_exe=desktop_exe,
    )
    return layout


def test_native_setup_tests_release_build_succeeds(tmp_path: Path) -> None:
    """SPEC §1.3 / test_windows_native_setup.py: Release build of kinaiya_setup_tests must not fail -Werror."""
    native_src = REPO_ROOT / "native" / "windows"
    build_dir = tmp_path / "build-release"
    cfg = subprocess.run(
        ["cmake", "-S", str(native_src), "-B", str(build_dir), "-DCMAKE_BUILD_TYPE=Release"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert cfg.returncode == 0, cfg.stderr
    bld = subprocess.run(
        ["cmake", "--build", str(build_dir), "--config", "Release"],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert bld.returncode == 0, f"Release build failed:\n{bld.stdout}\n{bld.stderr}"


def test_setup_uninstall_uses_host_python_and_refuses_generation_self_uninstall(
    tmp_path: Path,
) -> None:
    """setup_bridge --action uninstall refuses generation Python, while kinaiya-setup.exe --uninstall succeeds cleanly."""
    import time

    setup_exe, desktop_exe = _build_native_setup_release(tmp_path / "build")
    layout = _stage_minimal_install(tmp_path / "staged", setup_exe, desktop_exe)
    layout.data.mkdir(parents=True, exist_ok=True)
    (layout.data / "keep.txt").write_text("preserve", encoding="utf-8")
    gen_dir = active_generation_dir(layout)
    assert gen_dir is not None
    gen_py = gen_dir / "runtime" / "Scripts" / "python.exe"
    bridge_py = gen_dir / "source" / "services" / "distribution" / "setup_bridge.py"

    req = {
        "layout": {
            "install": str(layout.install),
            "data": str(layout.data),
            "config": str(layout.config),
            "workspace": str(layout.workspace),
            "cache": str(layout.cache),
            "bin": str(layout.bin),
        },
        "delete_data": False,
        "confirmation": None,
    }
    refused = subprocess.run(
        [str(gen_py), "-I", "-X", "utf8", str(bridge_py), "--action", "uninstall"],
        input=json.dumps(req),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert refused.returncode != 0
    refused_json = json.loads(refused.stdout.strip())
    assert refused_json["ok"] is False
    assert refused_json["code"] == "self_uninstall_refused"
    assert (layout.install / "current.json").is_file()

    # Running kinaiya-setup.exe --uninstall from inside layout.install uses host Python and succeeds.
    isolated_temp = tmp_path / "iso_temp"
    isolated_temp.mkdir()
    env = os.environ.copy()
    env["TMP"] = str(isolated_temp)
    env["TEMP"] = str(isolated_temp)

    res = subprocess.run(
        [
            str(layout.install / "kinaiya-setup.exe"),
            "--install-dir",
            str(layout.install),
            "--uninstall",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res.returncode == 0, f"stdout={res.stdout!r}\nstderr={res.stderr!r}"
    assert json.loads(res.stdout.strip())["ok"] is True
    time.sleep(2.5)
    assert not (layout.install / "current.json").exists()
    assert not (layout.install / "generations").exists()
    assert not (layout.bin / "kinaiya-desktop.exe").exists()
    assert not (layout.bin / "kinaiya.cmd").exists()
    assert not (layout.install / "kinaiya-setup.exe").exists()
    assert (layout.data / "keep.txt").is_file()


def test_inside_install_uninstall_preserves_temp_acl_and_reports_cli_error(tmp_path: Path) -> None:
    """Running installed kinaiya-setup.exe --uninstall must not strip %TEMP% ACLs or exit 0 silently on failure."""
    setup_exe, desktop_exe = _build_native_setup_release(tmp_path / "build")
    layout = _stage_minimal_install(tmp_path / "staged", setup_exe, desktop_exe, build_number=802)
    layout.data.mkdir(parents=True, exist_ok=True)

    isolated_temp = tmp_path / "isolated_temp"
    isolated_temp.mkdir()
    # Grant an extra user/builtin read ACE so we detect if EnsureOwnerOnlyDirectory strips %TEMP% ACEs.
    subprocess.run(
        ["icacls", str(isolated_temp), "/grant", "BUILTIN\\Users:(OI)(CI)(RX)"],
        check=True,
        capture_output=True,
        timeout=15,
    )
    env = os.environ.copy()
    env["TMP"] = str(isolated_temp)
    env["TEMP"] = str(isolated_temp)

    installed_setup = layout.install / "kinaiya-setup.exe"
    res = subprocess.run(
        [
            str(installed_setup),
            "--install-dir",
            str(layout.install),
            "--uninstall",
            "--delete-data",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    acl_after = subprocess.run(
        ["icacls", str(isolated_temp)],
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout
    assert "BUILTIN\\Users" in acl_after, f"%TEMP% ACL was clobbered:\n{acl_after}"
    # Missing --confirm-data-deletion DELETE must fail closed with JSON error, not exit 0 with empty stdout.
    assert res.returncode != 0, f"Expected failure, got rc=0 stdout={res.stdout!r}"
    assert json.loads(res.stdout.strip().splitlines()[-1])["ok"] is False


def test_desktop_launcher_rejects_junction_ancestor_in_install_root(tmp_path: Path) -> None:
    """kinaiya-desktop.exe must reject install-root.json pointing through a reparse-point ancestor."""
    _, desktop_exe = _build_native_setup_release(tmp_path / "build")
    local_app = tmp_path / "localappdata"
    local_app.mkdir()
    kroot = local_app / "Kinaiya"
    cfg_dir = kroot / "config"
    j_target = tmp_path / "j_target"
    j_link = tmp_path / "j_link"
    j_target.mkdir()
    mk = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(j_link), str(j_target)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert mk.returncode == 0, mk.stderr

    sub_inst = j_link / "inst"
    real_inst = j_target / "inst"
    gen_id = "b" * 32
    real_gen = real_inst / "generations" / gen_id
    real_desk = real_gen / "desktop"
    for d in (kroot, cfg_dir, real_inst, real_inst / "generations", real_gen, real_desk):
        ensure_owner_dir(d, inherit_children=True)

    def _write_owner_json(p: Path, obj: Any) -> None:
        p.write_text(json.dumps(obj), encoding="utf-8")
        harden_owner_only(p)

    _write_owner_json(cfg_dir / "install-root.json", {"install": str(sub_inst)})
    _write_owner_json(
        real_inst / "layout.json",
        {
            "install": str(sub_inst),
            "data": str(tmp_path / "data"),
            "config": str(cfg_dir / "config.json"),
            "workspace": str(tmp_path / "ws"),
            "cache": str(tmp_path / "cache"),
            "bin": str(tmp_path / "bin"),
        },
    )
    _write_owner_json(real_inst / "current.json", {"schema_version": 1, "generation": gen_id})
    _write_owner_json(
        real_gen / "receipt.json", {"release": {"version": "0.1.0"}, "source": "source"}
    )
    shutil.copy2(
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "whoami.exe",
        real_desk / "kinaiya_flutter.exe",
    )

    env = os.environ.copy()
    env["LOCALAPPDATA"] = str(local_app)
    proc = subprocess.Popen([str(desktop_exe)], env=env)
    try:
        rc = proc.wait(timeout=1.5)
        pytest.fail(f"kinaiya-desktop.exe bypassed junction ancestor check and exited {rc}")
    except subprocess.TimeoutExpired:
        # Blocked on error MessageBoxW (failed closed).
        proc.kill()
        proc.wait()


def test_setup_cli_and_zip_adversarial_boundaries(tmp_path: Path) -> None:
    """Verify CLI invalid args, rollback bounds, wizard stdin bounds, and ZIP local/central/DOS checks."""
    setup_exe, _ = _build_native_setup_release(tmp_path / "build")

    # Missing flag values and bogus channel
    for args in (["--channel"], ["--rollback"], ["--install-dir"], ["--channel", "bogus"]):
        r = subprocess.run([str(setup_exe), *args], capture_output=True, text=True, timeout=15)
        assert r.returncode == 2

    # Build a malformed desktop ZIP with local/central header mismatch & DOS reserved name
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, body in (
            ("kinaiya_flutter.exe", _make_pe_exe(0x8664, b"exe")),
            ("flutter_windows.dll", _make_pe_exe(0x8664, b"dll")),
            ("data/icudtl.dat", b"ICU"),
            ("data/app.so", b"AOT"),
            ("data/flutter_assets/AssetManifest.json", b"{}"),
        ):
            zf.writestr(zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0)), body)

    raw_zip = bytearray(buf.getvalue())
    orig_uncomp = struct.unpack_from("<I", raw_zip, 22)[0]
    struct.pack_into("<I", raw_zip, 22, orig_uncomp + 1)
    mismatch_zip = tmp_path / "mismatch.zip"
    mismatch_zip.write_bytes(bytes(raw_zip))

    with pytest.raises(ReleaseError):
        _read_and_validate_desktop_zip(mismatch_zip)
    with pytest.raises(InstallError):
        unpack_desktop(mismatch_zip, tmp_path / "out_mismatch")

    dos_zip = tmp_path / "dos.zip"
    with zipfile.ZipFile(dos_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, body in (
            ("kinaiya_flutter.exe", _make_pe_exe(0x8664, b"exe")),
            ("flutter_windows.dll", _make_pe_exe(0x8664, b"dll")),
            ("data/icudtl.dat", b"ICU"),
            ("data/app.so", b"AOT"),
            ("data/flutter_assets/AssetManifest.json", b"{}"),
            ("data/CON.txt", b"reserved"),
        ):
            zf.writestr(name, body)

    with pytest.raises(ReleaseError):
        _read_and_validate_desktop_zip(dos_zip)
    with pytest.raises(InstallError):
        unpack_desktop(dos_zip, tmp_path / "out_dos")


def test_setup_archive_rejects_oldgnu_tar_magic(tmp_path: Path) -> None:
    """setup_archive.cpp must reject GNU oldgnu ('ustar  \\0') headers instead of misparsing offset 345 as prefix."""
    import gzip

    setup_exe, _ = _build_native_setup_release(tmp_path / "build")
    bundle = tmp_path / "oldgnu_bundle"
    bundle.mkdir()
    sha = "9" * 40
    identity = {
        "schema_version": 1,
        "channel": "nightly",
        "version": f"0.1.0-nightly.809+{sha[:12]}",
        "build_number": 809,
        "source_sha": sha,
        "protocol_min": 1,
        "protocol_max": 1,
        "state_schema": 1,
        "min_updater": 1,
    }
    tag = release_tag(identity)
    src_name = f"kinaiya-{tag}-source.tar.gz"

    # Build a raw tar containing pyproject.toml, requirements-runtime.lock, plus an oldgnu entry
    def _tar_hdr(name: bytes, size: int, magic: bytes, ver: bytes, atime_prefix: bytes) -> bytes:
        hdr = bytearray(512)
        hdr[: len(name)] = name
        hdr[100:108] = b"0000644\x00"
        hdr[108:116] = b"0000000\x00"
        hdr[116:124] = b"0000000\x00"
        hdr[124:136] = f"{size:011o}\x00".encode("ascii")
        hdr[136:148] = b"14524317200\x00"
        hdr[148:156] = b"        "
        hdr[156:157] = b"0"
        hdr[257:263] = magic
        hdr[263:265] = ver
        hdr[345 : 345 + len(atime_prefix)] = atime_prefix
        chk = sum(hdr)
        hdr[148:156] = f"{chk:06o}\x00 ".encode("ascii")
        return bytes(hdr)

    tar_buf = bytearray()
    for fname, body in (
        (b"pyproject.toml", b"[project]\nname='k'\n"),
        (b"requirements-runtime.lock", b"# lock\n"),
    ):
        tar_buf += _tar_hdr(fname, len(body), b"ustar\x00", b"00", b"")
        tar_buf += body.ljust(((len(body) + 511) // 512) * 512, b"\x00")
    tar_buf += _tar_hdr(b"extra.txt", 1, b"ustar ", b" \x00", b"123456789")
    tar_buf += b"x".ljust(512, b"\x00")
    tar_buf += b"\x00" * 1024

    src_path = bundle / src_name
    with gzip.GzipFile(src_path, "wb", mtime=0) as gz:
        gz.write(bytes(tar_buf))

    raw = src_path.read_bytes()
    manifest = {
        **identity,
        "artifacts": [
            {
                "name": src_name,
                "platform": "linux",
                "architecture": "any",
                "role": "source",
                "url": f"{ROOT}/download/{tag}/{src_name}",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
            }
        ],
    }
    (bundle / "release-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    base = tmp_path / "lay"
    res = subprocess.run(
        [
            str(setup_exe),
            "--bundle",
            str(bundle),
            "--channel",
            "nightly",
            "--install-dir",
            str(base / "install"),
            "--data-dir",
            str(base / "data"),
            "--workspace",
            str(base / "workspace"),
            "--cache-dir",
            str(base / "cache"),
            "--bin-dir",
            str(base / "bin"),
            "--yes",
            "--no-wizard",
            "--no-shell-integration",
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert res.returncode != 0
    err_json = json.loads(res.stdout.strip().splitlines()[-1])
    assert err_json["ok"] is False
    assert "USTAR" in err_json["error"] or "ustar" in err_json["error"]

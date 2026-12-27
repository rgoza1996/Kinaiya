"""Black-box acceptance & regression tests for Windows desktop release manifest and bundling (SPEC §4)."""

from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from packages.distribution import releases
from scripts.build_release import build_release, validate_bundle

SHA = "b" * 40


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _make_pe_exe(machine: int = 0x8664, extra: bytes = b"") -> bytes:
    """Build a minimal syntactically valid DOS/PE executable header."""
    buf = bytearray(0xA0)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 0x84, machine)
    return bytes(buf) + extra


def _make_desktop_zip(
    path: Path,
    *,
    omit: str | None = None,
    extra_entries: list[tuple[zipfile.ZipInfo, bytes]] | None = None,
    desktop_launcher_bytes: bytes | None = None,
) -> Path:
    entries: dict[str, bytes] = {
        "kinaiya_flutter.exe": _make_pe_exe(0x8664, b"flutter-exe"),
        "kinaiya-desktop.exe": (
            desktop_launcher_bytes
            if desktop_launcher_bytes is not None
            else _make_pe_exe(0x8664, b"desktop-launcher")
        ),
        "flutter_windows.dll": _make_pe_exe(0x8664, b"flutter-dll"),
        "data/icudtl.dat": b"ICU_DATA_FIXTURE",
        "data/app.so": b"APP_AOT_FIXTURE",
        "data/flutter_assets/AssetManifest.json": b"{}",
    }
    if omit is not None:
        entries.pop(omit, None)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, body in sorted(entries.items()):
            zi = zipfile.ZipInfo(name, date_time=(2026, 1, 2, 3, 4, 5))
            zf.writestr(zi, body)
        for zi, body in extra_entries or []:
            zf.writestr(zi, body)
    return path


@pytest.fixture
def source_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "user.name", "Release fixture")
    for name, text in {
        "pyproject.toml": '[project]\nname="fixture"\nversion="0.1.0"\n',
        "requirements-runtime.lock": "# pinned fixture\n",
        "LICENSE": "Fixture license\n",
        "core/__init__.py": "VALUE = 'committed'\n",
        "packages/__init__.py": "",
        "services/__init__.py": "",
    }.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fixture")
    return repo


def test_releases_multi_role_windows_artifacts_and_select_artifact() -> None:
    tag = "v0.3.0"
    src_name = f"kinaiya-{tag}-source.tar.gz"
    setup_name = f"kinaiya-{tag}-windows-x86_64-setup.exe"
    desktop_name = f"kinaiya-{tag}-windows-x86_64-desktop.zip"

    manifest = {
        "schema_version": 1,
        "channel": "stable",
        "version": "0.3.0",
        "build_number": 200,
        "source_sha": SHA,
        "protocol_min": 1,
        "protocol_max": 1,
        "state_schema": 1,
        "min_updater": 1,
        "artifacts": [
            {
                "name": src_name,
                "platform": "linux",
                "architecture": "any",
                "role": "source",
                "url": f"{releases.ROOT}/download/{tag}/{src_name}",
                "sha256": hashlib.sha256(b"src").hexdigest(),
                "size": 3,
            },
            {
                "name": setup_name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "setup",
                "url": f"{releases.ROOT}/download/{tag}/{setup_name}",
                "sha256": hashlib.sha256(b"setup").hexdigest(),
                "size": 5,
            },
            {
                "name": desktop_name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "desktop",
                "url": f"{releases.ROOT}/download/{tag}/{desktop_name}",
                "sha256": hashlib.sha256(b"desktop").hexdigest(),
                "size": 7,
            },
        ],
    }

    assert releases.validate_manifest(manifest) == manifest
    assert (
        releases.select_artifact(manifest, "windows", "x86_64", role="setup")["name"] == setup_name
    )
    assert (
        releases.select_artifact(manifest, "windows", "x86_64", role="desktop")["name"]
        == desktop_name
    )
    # Backward compatibility when role is omitted
    assert releases.select_artifact(manifest, "linux", "x86_64")["name"] == src_name

    # Duplicate (platform, architecture, role) must be refused
    dup = json.loads(json.dumps(manifest))
    dup["artifacts"][2]["role"] = "setup"
    with pytest.raises(releases.ReleaseError):
        releases.validate_manifest(dup)

    # Unsupported role must be refused
    bad_role = json.loads(json.dumps(manifest))
    bad_role["artifacts"][1]["role"] = "driver"
    with pytest.raises(releases.ReleaseError):
        releases.validate_manifest(bad_role)


def test_build_release_windows_setup_and_desktop_zip_reproducible(
    source_repo: Path, tmp_path: Path
) -> None:
    sha = _git(source_repo, "rev-parse", "HEAD")
    setup_exe = tmp_path / "kinaiya-setup.exe"
    setup_exe.write_bytes(_make_pe_exe(0x8664, b"kinaiya-setup-payload"))
    desktop_zip = _make_desktop_zip(tmp_path / "raw-desktop.zip")

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    m1 = build_release(
        source_repo,
        out1,
        channel="nightly",
        version="0.3.0",
        build_number=301,
        source_sha=sha,
        windows_setup_exe=setup_exe,
        windows_desktop_zip=desktop_zip,
        windows_source_sha=sha,
    )
    m2 = build_release(
        source_repo,
        out2,
        channel="nightly",
        version="0.3.0",
        build_number=301,
        source_sha=sha,
        windows_setup_exe=setup_exe,
        windows_desktop_zip=desktop_zip,
        windows_source_sha=sha,
    )
    assert m1 == m2
    assert validate_bundle(out1) == m1

    setup_art = releases.select_artifact(m1, "windows", "x86_64", role="setup")
    desktop_art = releases.select_artifact(m1, "windows", "x86_64", role="desktop")
    assert setup_art["name"].endswith("-windows-x86_64-setup.exe")
    assert desktop_art["name"].endswith("-windows-x86_64-desktop.zip")

    # Byte-for-byte determinism across independent builds
    assert (out1 / setup_art["name"]).read_bytes() == (out2 / setup_art["name"]).read_bytes()
    assert (out1 / desktop_art["name"]).read_bytes() == (out2 / desktop_art["name"]).read_bytes()
    assert (out1 / "release-manifest.json").read_bytes() == (
        out2 / "release-manifest.json"
    ).read_bytes()

    # Packaged desktop ZIP includes release-identity.json matching source_sha and fixed timestamps
    with zipfile.ZipFile(out1 / desktop_art["name"], "r") as zf:
        assert "release-identity.json" in zf.namelist()
        ident = json.loads(zf.read("release-identity.json").decode("utf-8"))
        assert ident["source_sha"] == sha
        assert all(info.date_time == (1980, 1, 1, 0, 0, 0) for info in zf.infolist())


def test_build_release_refuses_invalid_setup_exe_and_sha_mismatch(
    source_repo: Path, tmp_path: Path
) -> None:
    sha = _git(source_repo, "rev-parse", "HEAD")
    desktop_zip = _make_desktop_zip(tmp_path / "raw-desktop.zip")

    # Non-PE / 32-bit x86 PE / truncated setup.exe must be refused
    for idx, bad_bytes in enumerate(
        (
            b"\x7fELF" + b"\x00" * 200,
            _make_pe_exe(0x014C, b"32-bit-x86"),
            b"MZ\x00\x00",
        )
    ):
        bad_exe = tmp_path / f"bad-{idx}.exe"
        bad_exe.write_bytes(bad_bytes)
        with pytest.raises(releases.ReleaseError):
            build_release(
                source_repo,
                tmp_path / f"out-bad-exe-{idx}",
                channel="nightly",
                version="0.3.0",
                build_number=302 + idx,
                source_sha=sha,
                windows_setup_exe=bad_exe,
                windows_desktop_zip=desktop_zip,
                windows_source_sha=sha,
            )

    # Mismatched windows_source_sha must be refused
    good_exe = tmp_path / "good-setup.exe"
    good_exe.write_bytes(_make_pe_exe(0x8664))
    with pytest.raises(releases.ReleaseError):
        build_release(
            source_repo,
            tmp_path / "out-bad-sha",
            channel="nightly",
            version="0.3.0",
            build_number=309,
            source_sha=sha,
            windows_setup_exe=good_exe,
            windows_desktop_zip=desktop_zip,
            windows_source_sha="f" * 40,
        )


@pytest.mark.parametrize(
    "omit_file",
    [
        "kinaiya_flutter.exe",
        "kinaiya-desktop.exe",
        "flutter_windows.dll",
        "data/icudtl.dat",
        "data/app.so",
    ],
)
def test_build_release_refuses_desktop_zip_missing_required_binaries(
    source_repo: Path, tmp_path: Path, omit_file: str
) -> None:
    sha = _git(source_repo, "rev-parse", "HEAD")
    setup_exe = tmp_path / "setup.exe"
    setup_exe.write_bytes(_make_pe_exe(0x8664))
    bad_zip = _make_desktop_zip(tmp_path / "incomplete-desktop.zip", omit=omit_file)

    with pytest.raises(releases.ReleaseError):
        build_release(
            source_repo,
            tmp_path / "out-missing",
            channel="nightly",
            version="0.3.0",
            build_number=310,
            source_sha=sha,
            windows_setup_exe=setup_exe,
            windows_desktop_zip=bad_zip,
            windows_source_sha=sha,
        )


@pytest.mark.parametrize(
    "attack",
    ["symlink", "traversal", "backslash", "ads", "case_collision", "hidden_dotfile"],
)
def test_build_release_refuses_unsafe_desktop_zip_entries(
    source_repo: Path, tmp_path: Path, attack: str
) -> None:
    sha = _git(source_repo, "rev-parse", "HEAD")
    setup_exe = tmp_path / "setup.exe"
    setup_exe.write_bytes(_make_pe_exe(0x8664))

    extra: list[tuple[zipfile.ZipInfo, bytes]] = []
    if attack == "symlink":
        zi = zipfile.ZipInfo("data/evil_link")
        zi.external_attr = 0o120777 << 16
        extra.append((zi, b"/outside"))
    elif attack == "traversal":
        extra.append((zipfile.ZipInfo("../outside.txt"), b"x"))
    elif attack == "backslash":
        zi = zipfile.ZipInfo("placeholder")
        zi.filename = r"data\evil.txt"
        extra.append((zi, b"x"))
    elif attack == "ads":
        extra.append((zipfile.ZipInfo("data/file.txt:stream"), b"x"))
    elif attack == "case_collision":
        extra.append((zipfile.ZipInfo("DATA/APP.SO"), b"colliding"))
    elif attack == "hidden_dotfile":
        extra.append((zipfile.ZipInfo(".env"), b"SECRET=1"))

    bad_zip = _make_desktop_zip(tmp_path / f"bad-{attack}.zip", extra_entries=extra)
    with pytest.raises(releases.ReleaseError):
        build_release(
            source_repo,
            tmp_path / f"out-{attack}",
            channel="nightly",
            version="0.3.0",
            build_number=320,
            source_sha=sha,
            windows_setup_exe=setup_exe,
            windows_desktop_zip=bad_zip,
            windows_source_sha=sha,
        )


def test_validate_bundle_rejects_tampered_windows_setup_and_desktop_zip(
    source_repo: Path, tmp_path: Path
) -> None:
    sha = _git(source_repo, "rev-parse", "HEAD")
    setup_exe = tmp_path / "setup.exe"
    setup_exe.write_bytes(_make_pe_exe(0x8664, b"payload"))
    desktop_zip = _make_desktop_zip(tmp_path / "raw-desktop.zip")

    out = tmp_path / "bundle"
    manifest = build_release(
        source_repo,
        out,
        channel="nightly",
        version="0.3.0",
        build_number=330,
        source_sha=sha,
        windows_setup_exe=setup_exe,
        windows_desktop_zip=desktop_zip,
        windows_source_sha=sha,
    )

    setup_art = releases.select_artifact(manifest, "windows", "x86_64", role="setup")
    desktop_art = releases.select_artifact(manifest, "windows", "x86_64", role="desktop")

    # 1. Tampering setup.exe without updating manifest fails digest check
    setup_path = out / setup_art["name"]
    orig_setup = setup_path.read_bytes()
    setup_path.write_bytes(orig_setup[:-1] + bytes([orig_setup[-1] ^ 0xFF]))
    with pytest.raises(releases.ReleaseError):
        validate_bundle(out)
    setup_path.write_bytes(orig_setup)

    # 2. Replacing setup.exe with non-x86_64 binary + re-signing manifest still fails PE check
    bad_pe = _make_pe_exe(0x014C, b"tampered-32bit")
    setup_path.write_bytes(bad_pe)
    mutated = json.loads(json.dumps(manifest))
    for art in mutated["artifacts"]:
        if art["name"] == setup_art["name"]:
            art["size"] = len(bad_pe)
            art["sha256"] = hashlib.sha256(bad_pe).hexdigest()
    (out / "release-manifest.json").write_text(json.dumps(mutated), encoding="utf-8")
    with pytest.raises(releases.ReleaseError):
        validate_bundle(out)
    setup_path.write_bytes(orig_setup)
    (out / "release-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # 3. Tampering desktop.zip identity + re-signing manifest fails identity check
    desktop_path = out / desktop_art["name"]
    repacked = tmp_path / "tampered-desktop.zip"
    with (
        zipfile.ZipFile(desktop_path, "r") as src_zf,
        zipfile.ZipFile(repacked, "w", compression=zipfile.ZIP_DEFLATED) as dst_zf,
    ):
        for info in src_zf.infolist():
            body = src_zf.read(info.filename)
            if info.filename == "release-identity.json":
                ident = json.loads(body.decode("utf-8"))
                ident["source_sha"] = "c" * 40
                body = json.dumps(ident).encode("utf-8")
            dst_zf.writestr(zipfile.ZipInfo(info.filename), body)
    desktop_path.write_bytes(repacked.read_bytes())
    mutated_desk = json.loads(json.dumps(manifest))
    raw_desk = desktop_path.read_bytes()
    for art in mutated_desk["artifacts"]:
        if art["name"] == desktop_art["name"]:
            art["size"] = len(raw_desk)
            art["sha256"] = hashlib.sha256(raw_desk).hexdigest()
    (out / "release-manifest.json").write_text(json.dumps(mutated_desk), encoding="utf-8")
    with pytest.raises(releases.ReleaseError):
        validate_bundle(out)

    # 4. Module CLI --validate exits non-zero on tampered bundle
    cli_res = subprocess.run(
        [sys.executable, "-m", "scripts.build_release", "--validate", str(out)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert cli_res.returncode != 0


def test_build_release_refuses_non_x64_desktop_launcher_in_zip(
    source_repo: Path, tmp_path: Path
) -> None:
    sha = _git(source_repo, "rev-parse", "HEAD")
    setup_exe = tmp_path / "setup.exe"
    setup_exe.write_bytes(_make_pe_exe(0x8664))
    bad_launcher_zip = _make_desktop_zip(
        tmp_path / "bad-launcher-desktop.zip",
        desktop_launcher_bytes=_make_pe_exe(0x014C, b"32-bit-launcher"),
    )
    with pytest.raises(releases.ReleaseError):
        build_release(
            source_repo,
            tmp_path / "out-bad-launcher",
            channel="nightly",
            version="0.3.0",
            build_number=340,
            source_sha=sha,
            windows_setup_exe=setup_exe,
            windows_desktop_zip=bad_launcher_zip,
            windows_source_sha=sha,
        )


def test_stage_runtime_stages_desktop_launcher_and_rollback_restores_setup_sha256(
    source_repo: Path, tmp_path: Path
) -> None:
    from services.distribution.installation import (
        IS_WINDOWS,
        Layout,
        active_generation_dir,
        current_receipt,
        rollback,
        stage_runtime,
    )

    if not IS_WINDOWS:
        pytest.skip("Windows desktop launcher and setup rollback regression test")

    sha = _git(source_repo, "rev-parse", "HEAD")
    setup_v1_bytes = _make_pe_exe(0x8664, b"kinaiya-setup-v1")
    setup_v2_bytes = _make_pe_exe(0x8664, b"kinaiya-setup-v2-updated")
    launcher_v1_bytes = _make_pe_exe(0x8664, b"kinaiya-desktop-v1")
    launcher_v2_bytes = _make_pe_exe(0x8664, b"kinaiya-desktop-v2")

    setup_v1 = tmp_path / "setup_v1.exe"
    setup_v2 = tmp_path / "setup_v2.exe"
    setup_v1.write_bytes(setup_v1_bytes)
    setup_v2.write_bytes(setup_v2_bytes)

    raw_zip_v1 = _make_desktop_zip(
        tmp_path / "raw_desktop_v1.zip",
        desktop_launcher_bytes=launcher_v1_bytes,
    )
    raw_zip_v2 = _make_desktop_zip(
        tmp_path / "raw_desktop_v2.zip",
        desktop_launcher_bytes=launcher_v2_bytes,
    )

    b1 = tmp_path / "bundle_v1"
    b2 = tmp_path / "bundle_v2"
    m1 = build_release(
        source_repo,
        b1,
        channel="nightly",
        version="0.3.0",
        build_number=351,
        source_sha=sha,
        windows_setup_exe=setup_v1,
        windows_desktop_zip=raw_zip_v1,
        windows_source_sha=sha,
    )
    m2 = build_release(
        source_repo,
        b2,
        channel="nightly",
        version="0.3.0",
        build_number=352,
        source_sha=sha,
        windows_setup_exe=setup_v2,
        windows_desktop_zip=raw_zip_v2,
        windows_source_sha=sha,
    )

    home = tmp_path / "home"
    base = home / "AppData" / "Local" / "Kinaiya"
    layout = Layout(
        install=base / "install",
        data=base / "data",
        config=base / "config" / "config.json",
        workspace=home / "Kinaiya Workspace",
        cache=base / "cache",
        bin=base / "bin",
    )

    def _venv_only(generation: Path, _source: Path) -> None:
        subprocess.run(
            [sys.executable, "-m", "venv", "--without-pip", str(generation / "runtime")],
            check=True,
            capture_output=True,
            timeout=60,
        )

    src1 = b1 / releases.select_artifact(m1, "linux", "any")["name"]
    dzip1 = b1 / releases.select_artifact(m1, "windows", "x86_64", role="desktop")["name"]
    setup1_path = b1 / releases.select_artifact(m1, "windows", "x86_64", role="setup")["name"]
    res1 = stage_runtime(
        layout,
        m1,
        archive=src1,
        desktop_zip=dzip1,
        setup_exe=setup1_path,
        prepare=_venv_only,
        busy=lambda: False,
    )
    gen1_id = res1["generation"]
    assert res1["desktop_staged"] is True
    assert res1["setup_staged"] is True
    assert res1["launcher_staged"] is True
    assert (layout.bin / "kinaiya-desktop.exe").read_bytes() == launcher_v1_bytes
    assert (layout.install / "kinaiya-setup.exe").read_bytes() == setup_v1_bytes
    assert current_receipt(layout)["setup_sha256"] == hashlib.sha256(setup_v1_bytes).hexdigest()

    src2 = b2 / releases.select_artifact(m2, "linux", "any")["name"]
    dzip2 = b2 / releases.select_artifact(m2, "windows", "x86_64", role="desktop")["name"]
    setup2_path = b2 / releases.select_artifact(m2, "windows", "x86_64", role="setup")["name"]
    res2 = stage_runtime(
        layout,
        m2,
        archive=src2,
        desktop_zip=dzip2,
        setup_exe=setup2_path,
        prepare=_venv_only,
        busy=lambda: False,
    )
    assert res2["generation"] != gen1_id
    assert (layout.bin / "kinaiya-desktop.exe").read_bytes() == launcher_v2_bytes
    assert (layout.install / "kinaiya-setup.exe").read_bytes() == setup_v2_bytes
    assert current_receipt(layout)["setup_sha256"] == hashlib.sha256(setup_v2_bytes).hexdigest()

    # Rollback across generations with differing kinaiya-setup.exe & kinaiya-desktop.exe digests
    rb = rollback(layout, gen1_id, busy=lambda: False)
    assert rb["action"] == "code_rollback"
    assert active_generation_dir(layout).name == gen1_id
    assert (layout.install / "kinaiya-setup.exe").read_bytes() == setup_v1_bytes
    assert (layout.bin / "kinaiya-desktop.exe").read_bytes() == launcher_v1_bytes
    assert current_receipt(layout)["setup_sha256"] == hashlib.sha256(setup_v1_bytes).hexdigest()

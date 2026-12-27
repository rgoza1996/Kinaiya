"""Unit tests for Windows distribution layout, current.json pointer, kinaiya.cmd, and releases."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from packages.distribution.releases import ReleaseError, validate_manifest
from scripts.build_release import EXPLICIT_SOURCE_FILES, validate_archive_name, validate_bundle
from services.distribution.installation import (
    IS_WINDOWS,
    PROTECTED_INSTALL_ROOTS,
    InstallError,
    Layout,
    active_generation_dir,
    launcher_text,
    source_artifact,
    validate_install_root,
)

pytestmark = pytest.mark.skipif(not IS_WINDOWS, reason="Windows distribution unit tests")


def test_layout_for_home_windows_paths_and_protected_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "Users" / "Alice"
    fake_local = fake_home / "AppData" / "Local"
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))

    layout = Layout.for_home(fake_home)
    assert layout.install == fake_local / "Kinaiya" / "install"
    assert layout.data == fake_local / "Kinaiya" / "data"
    assert layout.config == fake_local / "Kinaiya" / "config" / "config.json"
    assert layout.cache == fake_local / "Kinaiya" / "cache"
    assert layout.bin == fake_local / "Kinaiya" / "bin"
    assert layout.workspace == fake_home / "Kinaiya Workspace"
    layout.validate()

    assert any(r.upper() == "C:\\" for r in PROTECTED_INSTALL_ROOTS)
    for bad in (Path("C:\\"), Path(os.environ.get("SystemRoot", r"C:\Windows")), fake_home):
        with pytest.raises(InstallError):
            validate_install_root(bad, layout, home=fake_home)


def test_active_generation_dir_atomic_current_json(tmp_path: Path) -> None:
    home = tmp_path / "home"
    layout = Layout.for_home(home)
    layout.install.mkdir(parents=True)
    gen_id = "0123456789abcdef0123456789abcdef"
    gen_dir = layout.install / "generations" / gen_id
    gen_dir.mkdir(parents=True)

    assert active_generation_dir(layout) is None

    pointer = layout.install / "current.json"
    pointer.write_text(json.dumps({"generation": gen_id, "schema_version": 1}), encoding="utf-8")
    assert active_generation_dir(layout) == gen_dir

    # Reject invalid generation IDs or bad schema_version.
    pointer.write_text(
        json.dumps({"generation": "../escape", "schema_version": 1}), encoding="utf-8"
    )
    with pytest.raises(InstallError):
        active_generation_dir(layout)

    pointer.write_text(json.dumps({"generation": gen_id, "schema_version": 2}), encoding="utf-8")
    with pytest.raises(InstallError):
        active_generation_dir(layout)


def test_kinaiya_cmd_deterministic_and_preserves_metacharacters(tmp_path: Path) -> None:
    import base64
    import re

    home = tmp_path / "home"
    layout = Layout.for_home(home)
    text1 = launcher_text(layout)
    text2 = launcher_text(layout)
    assert text1 == text2
    m = re.search(r"-EncodedCommand\s+([A-Za-z0-9+/=]+)", text1)
    assert m is not None
    decoded_ps = base64.b64decode(m.group(1)).decode("utf-16-le")
    assert "current.json" in decoded_ps
    assert "runtime\\Scripts\\python.exe" in text1
    assert "%*" in text1

    # End-to-end execution of kinaiya.cmd shim preserving &, |, ^, and quoted args.
    gen_id = "abcdef0123456789abcdef0123456789"
    gen_dir = layout.install / "generations" / gen_id
    src_dir = gen_dir / "source"
    (src_dir / "services").mkdir(parents=True)
    (src_dir / "services" / "__init__.py").write_text("", encoding="utf-8")
    (src_dir / "services" / "launcher.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    scripts_dir = gen_dir / "runtime" / "Scripts"
    scripts_dir.mkdir(parents=True)
    # Copy real python.exe or use a tiny launcher batch/venv? Create a minimal venv or copy python.exe.
    # Creating a real venv ensures python.exe resolves its stdlib cleanly.
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(gen_dir / "runtime")],
        check=True,
        capture_output=True,
        timeout=30,
    )
    (layout.install / "current.json").write_text(
        json.dumps({"generation": gen_id, "schema_version": 1}), encoding="utf-8"
    )
    (gen_dir / "receipt.json").write_text(json.dumps({"source": "source"}), encoding="utf-8")
    layout.bin.mkdir(parents=True)
    cmd_path = layout.bin / "kinaiya.cmd"
    cmd_path.write_text(text1, encoding="utf-8")

    # Direct .cmd invocation passes quoted metacharacters (&, |, ^, quotes) verbatim
    # through cmd.exe %* into python.exe without cmd.exe `call` re-expansion.
    res = subprocess.run(
        [str(cmd_path), "echo", "a & b | c ^ d", 'say "hi"'],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    parsed_argv = json.loads(res.stdout.strip().splitlines()[-1])
    assert parsed_argv[-3:] == ["echo", "a & b | c ^ d", 'say "hi"']


def test_releases_and_build_release_support_windows_and_install_ps1(tmp_path: Path) -> None:
    assert "install.ps1" in EXPLICIT_SOURCE_FILES
    assert validate_archive_name("install.ps1") == "install.ps1"

    tag = "v0.1.0"
    sha = "a" * 40
    linux_name = f"kinaiya-{tag}-source.tar.gz"
    win_name = f"kinaiya-{tag}-windows-x86_64-source.tar.gz"

    bundle = tmp_path / "bundle"
    bundle.mkdir()

    def _make_tgz(path: Path) -> tuple[str, int]:
        identity = {
            "schema_version": 1,
            "channel": "stable",
            "version": "0.1.0",
            "build_number": 1,
            "source_sha": sha,
            "protocol_min": 1,
            "protocol_max": 1,
            "state_schema": 1,
            "min_updater": 1,
        }
        with tarfile.open(path, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
            for name, body in (
                ("release-identity.json", json.dumps(identity).encode("utf-8")),
                ("release-inventory.json", b"{}"),
                ("pyproject.toml", b"[project]\nname='kinaiya'\n"),
                ("requirements-runtime.lock", b"# lock\n"),
                ("LICENSE", b"Apache-2.0\n"),
                ("install.ps1", b"# win\n"),
            ):
                ti = tarfile.TarInfo(name)
                ti.size = len(body)
                import io

                tf.addfile(ti, io.BytesIO(body))
        raw = path.read_bytes()
        return hashlib.sha256(raw).hexdigest(), len(raw)

    l_sha, l_size = _make_tgz(bundle / linux_name)
    w_sha, w_size = _make_tgz(bundle / win_name)

    manifest = {
        "schema_version": 1,
        "channel": "stable",
        "version": "0.1.0",
        "build_number": 1,
        "source_sha": sha,
        "protocol_min": 1,
        "protocol_max": 1,
        "state_schema": 1,
        "min_updater": 1,
        "artifacts": [
            {
                "name": linux_name,
                "platform": "linux",
                "architecture": "any",
                "url": f"https://github.com/rgoza1996/Kinaiya/releases/download/{tag}/{linux_name}",
                "sha256": l_sha,
                "size": l_size,
            },
            {
                "name": win_name,
                "platform": "windows",
                "architecture": "x86_64",
                "url": f"https://github.com/rgoza1996/Kinaiya/releases/download/{tag}/{win_name}",
                "sha256": w_sha,
                "size": w_size,
            },
        ],
    }
    validate_manifest(manifest)
    (bundle / "release-manifest.json").write_bytes(json.dumps(manifest).encode("utf-8"))
    validated = validate_bundle(bundle)
    assert len(validated["artifacts"]) == 2
    assert source_artifact(manifest)["name"] == win_name

    bad_manifest = json.loads(json.dumps(manifest))
    bad_manifest["artifacts"][1]["platform"] = "solaris"
    with pytest.raises(ReleaseError):
        validate_manifest(bad_manifest)

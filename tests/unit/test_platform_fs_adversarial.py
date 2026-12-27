"""Adversarial NTFS path-safety, reparse-point, FileIdInfo, and concurrent replace tests."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from core.platform.fs import (
    UnsafePathError,
    atomic_replace,
    file_identity,
    has_reparse_point_ancestor,
    is_reparse_point,
    mkdir_nofollow,
    open_dir_nofollow,
    open_nofollow,
    rmdir_nofollow,
    stat_nofollow,
    unlink_nofollow,
    validate_windows_component,
    validate_windows_path,
)

IS_WINDOWS = sys.platform == "win32"

pytestmark = pytest.mark.skipif(not IS_WINDOWS, reason="Windows NTFS adversarial tests")


def _mklink_junction(link: Path, target: Path) -> None:
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, f"mklink /J failed: {res.stdout} {res.stderr}"


def test_ntfs_junction_rejected_across_fs_primitives(tmp_path: Path) -> None:
    real_dir = tmp_path / "RealTarget"
    real_dir.mkdir()
    secret = real_dir / "secret.txt"
    secret.write_text("classified", encoding="utf-8")

    junction = tmp_path / "EvilJunction"
    _mklink_junction(junction, real_dir)

    assert is_reparse_point(junction) is True
    assert is_reparse_point(junction, allow_af_unix=True) is True
    assert has_reparse_point_ancestor(junction / "secret.txt") is True
    assert has_reparse_point_ancestor(junction / "nested" / "file.txt") is True

    with pytest.raises(UnsafePathError):
        open_dir_nofollow(junction)

    with pytest.raises(UnsafePathError):
        open_nofollow(junction / "secret.txt", os.O_RDONLY)

    with pytest.raises(UnsafePathError):
        stat_nofollow(junction)

    with pytest.raises(UnsafePathError):
        mkdir_nofollow(junction / "newdir")

    with pytest.raises(UnsafePathError):
        unlink_nofollow(junction)

    with pytest.raises(UnsafePathError):
        rmdir_nofollow(junction)

    staging = tmp_path / "staged.txt"
    staging.write_text("payload", encoding="utf-8")
    with pytest.raises(UnsafePathError):
        atomic_replace(staging, junction / "secret.txt")

    # Also verify dir_fd traversal refuses opening a junction child.
    parent_fd = open_dir_nofollow(tmp_path)
    try:
        with pytest.raises(UnsafePathError):
            open_dir_nofollow("EvilJunction", dir_fd=parent_fd)
        with pytest.raises(UnsafePathError):
            open_nofollow("EvilJunction\\secret.txt", os.O_RDONLY, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


@pytest.mark.parametrize(
    "ads_path",
    [
        "file.txt:hidden",
        "file.txt:Zone.Identifier",
        "sub\\file.txt:stream:$DATA",
    ],
)
def test_alternate_data_streams_rejected(tmp_path: Path, ads_path: str) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / "file.txt").write_text("visible", encoding="utf-8")
    (sub / "file.txt").write_text("visible", encoding="utf-8")

    with pytest.raises(UnsafePathError):
        validate_windows_path(ads_path, relative=True)
    with pytest.raises(UnsafePathError):
        validate_windows_path(str(tmp_path / ads_path), relative=False)
    with pytest.raises(UnsafePathError):
        open_nofollow(tmp_path / ads_path, os.O_RDWR | os.O_CREAT)


@pytest.mark.parametrize(
    "reserved_name",
    ["CON", "con", "NUL", "PRN", "AUX", "COM1", "COM9", "LPT1.txt", "nul.json", "CONIN$"],
)
def test_dos_reserved_names_rejected(tmp_path: Path, reserved_name: str) -> None:
    with pytest.raises(UnsafePathError):
        validate_windows_component(reserved_name)
    with pytest.raises(UnsafePathError):
        validate_windows_path(str(tmp_path / reserved_name), relative=False)
    with pytest.raises(UnsafePathError):
        open_nofollow(tmp_path / reserved_name, os.O_RDWR | os.O_CREAT)


@pytest.mark.parametrize("bad_name", ["foo. ", "bar.", "baz ", "dir. "])
def test_trailing_dots_and_spaces_rejected(tmp_path: Path, bad_name: str) -> None:
    with pytest.raises(UnsafePathError):
        validate_windows_component(bad_name)
    with pytest.raises(UnsafePathError):
        validate_windows_path(str(tmp_path / bad_name), relative=False)
    with pytest.raises(UnsafePathError):
        open_nofollow(tmp_path / bad_name, os.O_RDWR | os.O_CREAT)


@pytest.mark.parametrize(
    "unsafe_path",
    [
        r"\\127.0.0.1\c$",
        "//127.0.0.1/c$/Windows",
        r"\\.\NUL",
        r"\\?\C:\Windows\System32",
        r"\??\C:\Windows\System32",
        "C:relative.txt",
    ],
)
def test_unc_and_device_paths_rejected(unsafe_path: str) -> None:
    with pytest.raises(UnsafePathError):
        validate_windows_path(unsafe_path, relative=False)
    with pytest.raises(UnsafePathError):
        open_nofollow(unsafe_path, os.O_RDONLY)


def test_hardlink_rejected(tmp_path: Path) -> None:
    orig = tmp_path / "Original.txt"
    orig.write_text("data", encoding="utf-8")
    alias = tmp_path / "Alias.txt"
    os.link(orig, alias)

    with pytest.raises(UnsafePathError, match="nNumberOfLinks=2"):
        open_nofollow(orig, os.O_RDONLY)
    with pytest.raises(UnsafePathError, match="nNumberOfLinks=2"):
        open_nofollow(alias, os.O_RDONLY)

    # Explicit opt-in still allows reading when caller explicitly permits existing hardlinks.
    fd = open_nofollow(orig, os.O_RDONLY, allow_existing_hardlinks=True)
    try:
        assert os.read(fd, 16) == b"data"
    finally:
        os.close(fd)


def test_case_folding_and_intermediate_alias_rejected(tmp_path: Path) -> None:
    sub = tmp_path / "MixedCaseDir"
    sub.mkdir()
    target = sub / "ConfigFile.json"
    target.write_text("{}", encoding="utf-8")

    # Canonical case succeeds.
    fd = open_nofollow(target, os.O_RDONLY)
    os.close(fd)

    # Leaf case mismatch rejected.
    with pytest.raises(UnsafePathError, match="canonicalization mismatch"):
        open_nofollow(sub / "configfile.json", os.O_RDONLY)

    # Intermediate directory case mismatch rejected.
    with pytest.raises(UnsafePathError, match="canonicalization mismatch"):
        open_nofollow(tmp_path / "mixedcasedir" / "ConfigFile.json", os.O_RDONLY)

    # Relative dir_fd case mismatch rejected.
    base_fd = open_dir_nofollow(tmp_path)
    try:
        with pytest.raises(UnsafePathError, match="canonicalization mismatch"):
            open_nofollow("mixedcasedir\\ConfigFile.json", os.O_RDONLY, dir_fd=base_fd)
    finally:
        os.close(base_fd)


def test_file_identity_128bit_distinctness_and_rename_stability(tmp_path: Path) -> None:
    a = tmp_path / "alpha.bin"
    b = tmp_path / "beta.bin"
    a.write_bytes(b"A")
    b.write_bytes(b"B")

    fda = open_nofollow(a, os.O_RDONLY)
    fdb = open_nofollow(b, os.O_RDONLY)
    try:
        id_a = file_identity(fda)
        id_b = file_identity(fdb)
        assert len(id_a) == 2
        assert isinstance(id_a[0], int)
        assert isinstance(id_a[1], bytes) and len(id_a[1]) == 16
        assert id_a != id_b
    finally:
        os.close(fda)
        os.close(fdb)

    # Atomic replace / rename of `a` -> `renamed_a.bin` preserves the 128-bit NTFS FileId.
    renamed = tmp_path / "renamed_a.bin"
    atomic_replace(a, renamed)
    fd_renamed = open_nofollow(renamed, os.O_RDONLY)
    try:
        assert file_identity(fd_renamed) == id_a
    finally:
        os.close(fd_renamed)


def test_concurrent_reader_and_atomic_replace_no_sharing_violation(tmp_path: Path) -> None:
    target = tmp_path / "live_state.json"
    target.write_bytes(b'{"seq":0}')

    errors: list[BaseException] = []
    stop = threading.Event()
    reads_completed = 0

    def reader_loop() -> None:
        nonlocal reads_completed
        try:
            while not stop.is_set():
                fd = open_nofollow(target, os.O_RDONLY, share_for_replace=True)
                try:
                    data = os.read(fd, 4096)
                    assert data.startswith(b'{"seq":') and data.endswith(b"}")
                    reads_completed += 1
                finally:
                    os.close(fd)
        except BaseException as exc:
            errors.append(exc)

    reader = threading.Thread(target=reader_loop, daemon=True)
    reader.start()
    try:
        for seq in range(1, 101):
            staged = tmp_path / f".live_state.tmp.{seq}"
            fd = open_nofollow(
                staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, share_for_replace=True
            )
            try:
                os.write(fd, f'{{"seq":{seq}}}'.encode("ascii"))
            finally:
                os.close(fd)
            atomic_replace(staged, target)
    finally:
        stop.set()
        reader.join(timeout=10)

    assert not errors, f"Concurrent reader/replace error: {errors!r}"
    assert reads_completed > 0
    assert target.read_bytes() == b'{"seq":100}'

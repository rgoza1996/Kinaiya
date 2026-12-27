"""Unit tests for core.platform.security with independent Win32 GetSecurityInfo verification."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.platform.fs import open_nofollow
from core.platform.security import (
    SecurityBoundaryError,
    current_user_sid,
    ensure_owner_dir,
    harden_owner_only,
    verify_owner_only,
)

IS_WINDOWS = sys.platform == "win32"

pytestmark = pytest.mark.skipif(not IS_WINDOWS, reason="Windows ACL verification tests")


def _independent_get_security_info(path: Path, *, is_dir: bool) -> dict[str, object]:
    """Read owner, SD control flags, and all ACEs directly via advapi32.GetSecurityInfo."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _ACL_SIZE_INFORMATION = 2
    _OPEN_EXISTING = 3
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _READ_CONTROL = 0x00020000
    _FILE_SHARE_ALL = 0x00000007
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _ACL_SIZE_INFO(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class _ACE_HEADER(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
        ]

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD
    advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi32.GetLengthSid.restype = wintypes.DWORD
    advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL

    def sddl_bytes(sddl: str) -> bytes:
        ptr = ctypes.c_void_p()
        assert advapi32.ConvertStringSidToSidW(sddl, ctypes.byref(ptr))
        try:
            return ctypes.string_at(ptr, advapi32.GetLengthSid(ptr))
        finally:
            kernel32.LocalFree(ptr)

    flags = _FILE_FLAG_OPEN_REPARSE_POINT | (_FILE_FLAG_BACKUP_SEMANTICS if is_dir else 0)
    handle = kernel32.CreateFileW(
        str(path), _READ_CONTROL, _FILE_SHARE_ALL, None, _OPEN_EXISTING, flags, None
    )
    assert handle != _INVALID_HANDLE_VALUE and handle is not None
    sd = ctypes.c_void_p()
    try:
        owner_ptr = ctypes.c_void_p()
        dacl_ptr = ctypes.c_void_p()
        rc = advapi32.GetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_ptr),
            None,
            ctypes.byref(dacl_ptr),
            None,
            ctypes.byref(sd),
        )
        assert rc == 0
        control = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        assert advapi32.GetSecurityDescriptorControl(
            sd, ctypes.byref(control), ctypes.byref(revision)
        )
        owner_bytes = ctypes.string_at(owner_ptr, advapi32.GetLengthSid(owner_ptr))
        aces: list[tuple[int, int, bytes]] = []
        if dacl_ptr.value:
            info = _ACL_SIZE_INFO()
            assert advapi32.GetAclInformation(
                dacl_ptr, ctypes.byref(info), ctypes.sizeof(info), _ACL_SIZE_INFORMATION
            )
            for idx in range(info.AceCount):
                ace_ptr = ctypes.c_void_p()
                assert advapi32.GetAce(dacl_ptr, idx, ctypes.byref(ace_ptr))
                hdr = ctypes.cast(ace_ptr, ctypes.POINTER(_ACE_HEADER)).contents
                sid_ptr = ctypes.c_void_p(ace_ptr.value + 8)
                sid_bytes = ctypes.string_at(sid_ptr, advapi32.GetLengthSid(sid_ptr))
                aces.append((int(hdr.AceType), int(hdr.AceFlags), sid_bytes))
        return {
            "owner_sid": owner_bytes,
            "control": int(control.value),
            "has_dacl": bool(dacl_ptr.value),
            "aces": aces,
            "forbidden_sids": {
                "Everyone": sddl_bytes("S-1-1-0"),
                "Users": sddl_bytes("S-1-5-32-545"),
                "AuthenticatedUsers": sddl_bytes("S-1-5-11"),
                "AllAppPackages": sddl_bytes("S-1-15-2-1"),
                "AllRestrictedAppPackages": sddl_bytes("S-1-15-2-2"),
            },
        }
    finally:
        if sd.value:
            kernel32.LocalFree(sd)
        kernel32.CloseHandle(handle)


def _assert_strict_owner_only(
    path: Path, *, is_dir: bool = False, allow_dir_inherit: bool = False
) -> None:
    info = _independent_get_security_info(path, is_dir=is_dir)
    control = info["control"]
    assert control & 0x0004  # SE_DACL_PRESENT
    assert control & 0x1000  # SE_DACL_PROTECTED
    assert info["has_dacl"] is True
    assert info["owner_sid"] == current_user_sid()

    aces = info["aces"]
    assert len(aces) == 1
    ace_type, ace_flags, ace_sid = aces[0]
    assert ace_type == 0  # ACCESS_ALLOWED_ACE_TYPE
    assert (ace_flags & 0x10) == 0  # zero INHERITED_ACE
    if not is_dir or not allow_dir_inherit:
        assert ace_flags == 0
    assert ace_sid == current_user_sid()
    for name, bad_sid in info["forbidden_sids"].items():
        assert ace_sid != bad_sid, f"Unexpected grant for {name}"


def test_harden_and_verify_owner_only_on_file_path_and_fd(tmp_path: Path) -> None:
    secret_file = tmp_path / "secret.bin"
    secret_file.write_bytes(b"top-secret")

    harden_owner_only(secret_file, is_dir=False)
    verify_owner_only(secret_file, is_dir=False, label="secret")
    _assert_strict_owner_only(secret_file, is_dir=False)

    fd_file = tmp_path / "secret_fd.bin"
    fd = open_nofollow(fd_file, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        harden_owner_only(fd, is_dir=False)
        verify_owner_only(fd, is_dir=False, label="secret_fd")
    finally:
        os.close(fd)
    _assert_strict_owner_only(fd_file, is_dir=False)


def test_harden_and_verify_owner_only_on_directory(tmp_path: Path) -> None:
    priv_dir = tmp_path / "nested" / "private_dir"
    ensure_owner_dir(priv_dir)
    verify_owner_only(priv_dir, is_dir=True, label="private_dir")
    _assert_strict_owner_only(priv_dir, is_dir=True, allow_dir_inherit=False)


@pytest.mark.parametrize(
    "icacls_args",
    [
        ["/grant", "*S-1-1-0:(R)"],  # Everyone
        ["/grant", "*S-1-5-32-545:(R)"],  # BUILTIN\Users
        ["/grant", "*S-1-15-2-1:(R)"],  # ALL APPLICATION PACKAGES
        ["/grant", "*S-1-15-2-2:(R)"],  # ALL RESTRICTED APPLICATION PACKAGES
        ["/inheritance:e"],  # Re-enable DACL inheritance
        [
            "/deny",
            "*S-1-15-2-1:(W)",
        ],  # Non-allow (DENY) ACE without locking owner out of READ_CONTROL
    ],
)
def test_verify_owner_only_rejects_synthetic_insecure_acls_from_icacls(
    tmp_path: Path, icacls_args: list[str]
) -> None:
    target = tmp_path / "insecure.txt"
    target.write_text("sensitive", encoding="utf-8")
    harden_owner_only(target, is_dir=False)
    verify_owner_only(target, is_dir=False)

    res = subprocess.run(
        ["icacls", str(target), *icacls_args],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, f"icacls failed: {res.stdout} {res.stderr}"

    with pytest.raises(SecurityBoundaryError):
        verify_owner_only(target, is_dir=False, label="insecure")

    # Re-hardening strips the synthetic insecure grants and restores PROTECTED_DACL.
    harden_owner_only(target, is_dir=False)
    verify_owner_only(target, is_dir=False, label="rehardened")
    _assert_strict_owner_only(target, is_dir=False)


def test_security_rejects_reparse_point_and_hardlink(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    harden_owner_only(real_dir, is_dir=True)
    junction = tmp_path / "junction_dir"
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(real_dir)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr

    with pytest.raises(SecurityBoundaryError):
        verify_owner_only(junction, is_dir=True, label="junction")
    with pytest.raises(SecurityBoundaryError):
        harden_owner_only(junction, is_dir=True)
    with pytest.raises(SecurityBoundaryError):
        ensure_owner_dir(junction / "sub")

    orig = tmp_path / "orig.txt"
    orig.write_text("abc", encoding="utf-8")
    harden_owner_only(orig, is_dir=False)
    link = tmp_path / "hardlink.txt"
    os.link(orig, link)
    with pytest.raises(SecurityBoundaryError):
        verify_owner_only(orig, is_dir=False, label="hardlinked")
    with pytest.raises(SecurityBoundaryError):
        harden_owner_only(link, is_dir=False)

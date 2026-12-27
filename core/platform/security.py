"""Cross-platform owner-only ACL/mode hardening and verification."""

from __future__ import annotations

import ctypes
import functools
import os
import stat
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"


class SecurityBoundaryError(PermissionError):
    """Raised when file or directory ownership/ACL security invariants fail."""


if IS_WINDOWS:
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1

    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000

    _SE_DACL_PRESENT = 0x0004
    _SE_DACL_PROTECTED = 0x1000

    _ACL_REVISION = 2
    _ACL_SIZE_INFORMATION = 2
    _ACCESS_ALLOWED_ACE_TYPE = 0
    _INHERITED_ACE = 0x10
    _OBJECT_INHERIT_ACE = 0x01
    _CONTAINER_INHERIT_ACE = 0x02

    _FILE_ALL_ACCESS = 0x001F01FF
    _READ_CONTROL = 0x00020000
    _WRITE_DAC = 0x00040000
    _WRITE_OWNER = 0x00080000
    _FILE_READ_ATTRIBUTES = 0x0080

    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_ATTRIBUTE_DIRECTORY = 0x0010
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    _FILE_STANDARD_INFO = 1
    _FILE_ATTRIBUTE_TAG_INFO = 9

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Sid", ctypes.c_void_p),
            ("Attributes", wintypes.DWORD),
        ]

    class _ACL_SIZE_INFORMATION_STRUCT(ctypes.Structure):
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

    class _FILE_STANDARD_INFO_STRUCT(ctypes.Structure):
        _fields_ = [
            ("AllocationSize", ctypes.c_int64),
            ("EndOfFile", ctypes.c_int64),
            ("NumberOfLinks", wintypes.DWORD),
            ("DeletePending", wintypes.BOOLEAN),
            ("Directory", wintypes.BOOLEAN),
        ]

    class _FILE_ATTRIBUTE_TAG_INFO_STRUCT(ctypes.Structure):
        _fields_ = [
            ("FileAttributes", wintypes.DWORD),
            ("ReparseTag", wintypes.DWORD),
        ]

    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileInformationByHandleEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL

    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
    _advapi32.GetLengthSid.restype = wintypes.DWORD
    _advapi32.CopySid.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    _advapi32.CopySid.restype = wintypes.BOOL
    _advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _advapi32.EqualSid.restype = wintypes.BOOL
    _advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    _advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    _advapi32.InitializeAcl.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
    _advapi32.InitializeAcl.restype = wintypes.BOOL
    _advapi32.AddAccessAllowedAceEx.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _advapi32.AddAccessAllowedAceEx.restype = wintypes.BOOL
    _advapi32.SetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _advapi32.SetSecurityInfo.restype = wintypes.DWORD
    _advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _advapi32.GetSecurityInfo.restype = wintypes.DWORD
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    _advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    _advapi32.GetAclInformation.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    _advapi32.GetAce.restype = wintypes.BOOL

    @functools.lru_cache(maxsize=16)
    def _well_known_sid_bytes(sddl: str) -> bytes:
        sid_ptr = ctypes.c_void_p()
        if not _advapi32.ConvertStringSidToSidW(sddl, ctypes.byref(sid_ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            length = _advapi32.GetLengthSid(sid_ptr)
            return ctypes.string_at(sid_ptr, length)
        finally:
            _kernel32.LocalFree(sid_ptr)

    _FORBIDDEN_WELL_KNOWN_SDDLS = (
        "S-1-1-0",  # Everyone
        "S-1-5-32-545",  # BUILTIN\Users
        "S-1-5-11",  # Authenticated Users
        "S-1-15-2-1",  # ALL APPLICATION PACKAGES
        "S-1-15-2-2",  # ALL RESTRICTED APPLICATION PACKAGES
    )
    _ALLOWED_PRE_HARDEN_DIR_SDDLS = (
        "S-1-5-18",  # NT AUTHORITY\SYSTEM
        "S-1-5-32-544",  # BUILTIN\Administrators
        "S-1-3-4",  # OWNER RIGHTS
    )

    def _sid_equal(ptr_a: int | ctypes.c_void_p, raw_b: bytes) -> bool:
        buf_b = ctypes.create_string_buffer(raw_b, len(raw_b))
        return bool(_advapi32.EqualSid(ptr_a, ctypes.byref(buf_b)))

    def _open_security_handle(
        path: Path,
        *,
        desired_access: int,
        is_dir: bool,
    ) -> wintypes.HANDLE:
        flags = _FILE_FLAG_OPEN_REPARSE_POINT
        if is_dir:
            flags |= _FILE_FLAG_BACKUP_SEMANTICS
        handle = _kernel32.CreateFileW(
            str(path),
            desired_access,
            0x00000007,  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
            None,
            _OPEN_EXISTING,
            flags,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE or handle is None:
            err = ctypes.get_last_error()
            raise ctypes.WinError(err)
        return handle

    def _check_handle_type_and_reparse(
        handle: wintypes.HANDLE,
        *,
        is_dir: bool,
        label: str,
        check_nlink: bool = True,
    ) -> None:
        tag = _FILE_ATTRIBUTE_TAG_INFO_STRUCT()
        if not _kernel32.GetFileInformationByHandleEx(
            handle,
            _FILE_ATTRIBUTE_TAG_INFO,
            ctypes.byref(tag),
            ctypes.sizeof(tag),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if tag.FileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise SecurityBoundaryError(f"{label} must not be a reparse point or symlink")
        actual_dir = bool(tag.FileAttributes & _FILE_ATTRIBUTE_DIRECTORY)
        if is_dir and not actual_dir:
            raise SecurityBoundaryError(f"{label} must be a directory")
        if not is_dir and actual_dir:
            raise SecurityBoundaryError(f"{label} must be a regular file")
        if not is_dir and check_nlink:
            std = _FILE_STANDARD_INFO_STRUCT()
            if not _kernel32.GetFileInformationByHandleEx(
                handle,
                _FILE_STANDARD_INFO,
                ctypes.byref(std),
                ctypes.sizeof(std),
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if std.NumberOfLinks != 1:
                raise SecurityBoundaryError(f"{label} must not have hard links")


@functools.lru_cache(maxsize=1)
def current_user_sid() -> bytes:
    """Return raw current user SID bytes on Windows, or uid bytes on POSIX."""
    if not IS_WINDOWS:
        return str(os.geteuid()).encode("ascii")
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(
        _kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD(0)
        _advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not _advapi32.GetTokenInformation(
            token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        tok_user = ctypes.cast(buf, ctypes.POINTER(_SID_AND_ATTRIBUTES)).contents
        sid_len = _advapi32.GetLengthSid(tok_user.Sid)
        out = ctypes.create_string_buffer(sid_len)
        if not _advapi32.CopySid(sid_len, out, tok_user.Sid):
            raise ctypes.WinError(ctypes.get_last_error())
        return bytes(out)
    finally:
        _kernel32.CloseHandle(token)


def harden_owner_only(
    path_or_fd: Path | str | int,
    *,
    is_dir: bool = False,
    inherit_for_private_dir: bool = False,
) -> None:
    """Enforce owner-only permissions (0o600/0o700 on POSIX; PROTECTED_DACL on Windows)."""
    if not IS_WINDOWS:
        mode = 0o700 if is_dir else 0o600
        if isinstance(path_or_fd, int):
            os.fchmod(path_or_fd, mode)
        else:
            os.chmod(path_or_fd, mode)
        return

    owned_handle: wintypes.HANDLE | None = None
    if isinstance(path_or_fd, int):
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(path_or_fd))
    else:
        owned_handle = _open_security_handle(
            Path(path_or_fd),
            desired_access=_READ_CONTROL | _WRITE_DAC | _WRITE_OWNER | _FILE_READ_ATTRIBUTES,
            is_dir=is_dir,
        )
        handle = owned_handle

    try:
        _check_handle_type_and_reparse(
            handle, is_dir=is_dir, label=str(path_or_fd), check_nlink=True
        )
        user_sid = current_user_sid()
        sid_buf = ctypes.create_string_buffer(user_sid, len(user_sid))
        acl_size = 64 + len(user_sid) + 16
        acl_buf = ctypes.create_string_buffer(acl_size)
        if not _advapi32.InitializeAcl(acl_buf, acl_size, _ACL_REVISION):
            raise ctypes.WinError(ctypes.get_last_error())
        ace_flags = (
            (_OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE)
            if (is_dir and inherit_for_private_dir)
            else 0
        )
        if not _advapi32.AddAccessAllowedAceEx(
            acl_buf,
            _ACL_REVISION,
            ace_flags,
            _FILE_ALL_ACCESS,
            ctypes.byref(sid_buf),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        sec_info = (
            _OWNER_SECURITY_INFORMATION
            | _DACL_SECURITY_INFORMATION
            | _PROTECTED_DACL_SECURITY_INFORMATION
        )
        rc = _advapi32.SetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            sec_info,
            ctypes.byref(sid_buf),
            None,
            acl_buf,
            None,
        )
        if rc != 0:
            raise ctypes.WinError(rc)
    finally:
        if owned_handle is not None:
            _kernel32.CloseHandle(owned_handle)


def verify_owner_only(
    path_or_fd: Path | str | int,
    *,
    is_dir: bool = False,
    label: str = "file",
) -> None:
    """Verify strict owner-only mode/ACL with zero non-owner or inherited grants."""
    if not IS_WINDOWS:
        if isinstance(path_or_fd, int):
            st = os.fstat(path_or_fd)
        else:
            p = Path(path_or_fd)
            if p.is_symlink():
                raise SecurityBoundaryError(f"{label} must not be a symlink")
            st = p.stat(follow_symlinks=False)
        if is_dir:
            if not stat.S_ISDIR(st.st_mode):
                raise SecurityBoundaryError(f"{label} must be a directory")
        else:
            if not stat.S_ISREG(st.st_mode):
                raise SecurityBoundaryError(f"{label} must be a regular file")
            if st.st_nlink != 1:
                raise SecurityBoundaryError(f"{label} must not have hard links")
        if st.st_uid != os.geteuid():
            raise SecurityBoundaryError(f"{label} must be owned by the current user")
        if st.st_mode & 0o077:
            raise SecurityBoundaryError(f"{label} must not grant group or world permissions")
        return

    owned_handle: wintypes.HANDLE | None = None
    if isinstance(path_or_fd, int):
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(path_or_fd))
    else:
        owned_handle = _open_security_handle(
            Path(path_or_fd),
            desired_access=_READ_CONTROL | _FILE_READ_ATTRIBUTES,
            is_dir=is_dir,
        )
        handle = owned_handle

    sd = ctypes.c_void_p()
    try:
        _check_handle_type_and_reparse(handle, is_dir=is_dir, label=label, check_nlink=True)
        owner_sid = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        rc = _advapi32.GetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_sid),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        if rc != 0:
            raise ctypes.WinError(rc)
        if not owner_sid.value or not _sid_equal(owner_sid, current_user_sid()):
            raise SecurityBoundaryError(f"{label} must be owned by the current user")

        control = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        if not _advapi32.GetSecurityDescriptorControl(
            sd, ctypes.byref(control), ctypes.byref(revision)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not (control.value & _SE_DACL_PRESENT):
            raise SecurityBoundaryError(f"{label} must have an explicit DACL")
        if not (control.value & _SE_DACL_PROTECTED):
            raise SecurityBoundaryError(f"{label} DACL must be protected (no inheritance)")
        if not dacl.value:
            raise SecurityBoundaryError(f"{label} must not have a NULL DACL")

        size_info = _ACL_SIZE_INFORMATION_STRUCT()
        if not _advapi32.GetAclInformation(
            dacl,
            ctypes.byref(size_info),
            ctypes.sizeof(size_info),
            _ACL_SIZE_INFORMATION,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if size_info.AceCount < 1:
            raise SecurityBoundaryError(f"{label} DACL must grant current user access")

        user_sid = current_user_sid()
        forbidden = [_well_known_sid_bytes(sddl) for sddl in _FORBIDDEN_WELL_KNOWN_SDDLS]
        for idx in range(size_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not _advapi32.GetAce(dacl, idx, ctypes.byref(ace_ptr)):
                raise ctypes.WinError(ctypes.get_last_error())
            header = ctypes.cast(ace_ptr, ctypes.POINTER(_ACE_HEADER)).contents
            if header.AceType != _ACCESS_ALLOWED_ACE_TYPE:
                raise SecurityBoundaryError(f"{label} DACL contains non-allow ACE")
            if header.AceFlags & _INHERITED_ACE:
                raise SecurityBoundaryError(f"{label} DACL contains inherited ACE")
            if not is_dir and header.AceFlags != 0:
                raise SecurityBoundaryError(f"{label} file DACL must have zero ACE flags")
            ace_sid = ctypes.c_void_p(ace_ptr.value + 8)
            for bad_sid in forbidden:
                if _sid_equal(ace_sid, bad_sid):
                    raise SecurityBoundaryError(f"{label} DACL grants access to a forbidden SID")
            if not _sid_equal(ace_sid, user_sid):
                raise SecurityBoundaryError(f"{label} DACL grants access to a non-owner SID")
    finally:
        if sd.value:
            _kernel32.LocalFree(sd)
        if owned_handle is not None:
            _kernel32.CloseHandle(owned_handle)


def _existing_object_upgradeable(handle: wintypes.HANDLE, *, is_dir: bool) -> bool:
    """Return True iff an existing Windows object has only safe OS-inherited ACEs and owner == user."""
    sd = ctypes.c_void_p()
    try:
        _check_handle_type_and_reparse(handle, is_dir=is_dir, label=str(handle), check_nlink=True)
        owner_sid = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        rc = _advapi32.GetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner_sid),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        if rc != 0:
            raise ctypes.WinError(rc)
        if not owner_sid.value or not _sid_equal(owner_sid, current_user_sid()):
            return False
        if not dacl.value:
            return False
        size_info = _ACL_SIZE_INFORMATION_STRUCT()
        if not _advapi32.GetAclInformation(
            dacl,
            ctypes.byref(size_info),
            ctypes.sizeof(size_info),
            _ACL_SIZE_INFORMATION,
        ):
            return False
        allowed = [current_user_sid()] + [
            _well_known_sid_bytes(sddl) for sddl in _ALLOWED_PRE_HARDEN_DIR_SDDLS
        ]
        for idx in range(size_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not _advapi32.GetAce(dacl, idx, ctypes.byref(ace_ptr)):
                return False
            header = ctypes.cast(ace_ptr, ctypes.POINTER(_ACE_HEADER)).contents
            if header.AceType != _ACCESS_ALLOWED_ACE_TYPE:
                return False
            ace_sid = ctypes.c_void_p(ace_ptr.value + 8)
            if not any(_sid_equal(ace_sid, ok_sid) for ok_sid in allowed):
                return False
        return True
    finally:
        if sd.value:
            _kernel32.LocalFree(sd)


def is_upgradeable_owner_fd(fd: int, *, is_dir: bool = False) -> bool:
    """Return True if an open fd is owned by current user with no forbidden grants."""
    if not IS_WINDOWS:
        st = os.fstat(fd)
        return st.st_uid == os.geteuid() and (
            stat.S_ISDIR(st.st_mode) if is_dir else stat.S_ISREG(st.st_mode) and st.st_nlink == 1
        )
    return _existing_object_upgradeable(wintypes.HANDLE(msvcrt.get_osfhandle(fd)), is_dir=is_dir)


def _existing_dir_upgradeable(path: Path) -> bool:
    """Return True iff an existing Windows dir has only safe OS-inherited ACEs and owner == user."""
    handle = _open_security_handle(
        path,
        desired_access=_READ_CONTROL | _FILE_READ_ATTRIBUTES,
        is_dir=True,
    )
    try:
        return _existing_object_upgradeable(handle, is_dir=True)
    finally:
        _kernel32.CloseHandle(handle)


def ensure_owner_dir(path: Path | str, *, inherit_children: bool = False) -> Path:
    """Create and verify an owner-only directory without traversing symlinks/junctions."""
    target = Path(os.path.abspath(path))
    if not IS_WINDOWS:
        cur = Path(target.anchor or "/")
        for part in target.parts[1:] if target.is_absolute() else target.parts:
            cur = cur / part
            if cur.is_symlink():
                raise SecurityBoundaryError(f"Directory path contains a symlink: {cur}")
            if not os.path.lexists(cur):
                try:
                    cur.mkdir(mode=0o700)
                    os.chmod(cur, 0o700)
                except FileExistsError:
                    if cur.is_symlink():
                        raise SecurityBoundaryError(
                            f"Directory path contains a symlink: {cur}"
                        ) from None
        st = target.stat(follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode):
            raise SecurityBoundaryError(f"{target} must be a directory")
        if st.st_uid != os.geteuid():
            raise SecurityBoundaryError(f"{target} must be owned by the current user")
        if st.st_mode & 0o022:
            raise SecurityBoundaryError(f"{target} must not grant group or world write permissions")
        if st.st_mode & 0o077:
            os.chmod(target, 0o700)
        verify_owner_only(target, is_dir=True, label=str(target))
        return target

    # Walk components from drive root to target, verifying no reparse points
    # and hardening any newly created directories.
    cur = Path(target.anchor)
    rel_parts = target.parts[1:] if target.is_absolute() else target.parts
    for idx, part in enumerate(rel_parts):
        cur = cur / part
        if not os.path.lexists(cur):
            try:
                cur.mkdir()
                harden_owner_only(
                    cur,
                    is_dir=True,
                    inherit_for_private_dir=(inherit_children and idx == len(rel_parts) - 1),
                )
                verify_owner_only(cur, is_dir=True, label=str(cur))
                continue
            except FileExistsError:
                pass
        st = os.lstat(cur)
        if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise SecurityBoundaryError(f"Directory path contains a reparse point: {cur}")
        if not stat.S_ISDIR(st.st_mode):
            raise SecurityBoundaryError(f"Directory path component is not a directory: {cur}")
        if idx == len(rel_parts) - 1:
            try:
                verify_owner_only(cur, is_dir=True, label=str(cur))
            except SecurityBoundaryError:
                if not _existing_dir_upgradeable(cur):
                    raise
                harden_owner_only(cur, is_dir=True, inherit_for_private_dir=True)
                verify_owner_only(cur, is_dir=True, label=str(cur))
    return target

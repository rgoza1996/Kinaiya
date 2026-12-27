"""Integration tests verifying Windows owner-only PROTECTED_DACL ACLs on credential files."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from core.platform.security import current_user_sid
from core.platform.storage import harden_sqlite_siblings, open_protected_sqlite
from services.settings.custom_providers_env import CustomProvidersEnvStore
from services.settings.provider_catalog import ProviderCatalog, ProviderChange

IS_WINDOWS = sys.platform == "win32"

pytestmark = pytest.mark.skipif(not IS_WINDOWS, reason="Windows credential ACL integration tests")


def _load_auth_module():
    """Import services.common.auth, falling back only if fastapi is absent in local Python."""
    try:
        from services.common import auth

        return auth
    except ModuleNotFoundError as exc:
        if exc.name != "fastapi" or importlib.util.find_spec("fastapi") is not None:
            raise
        stub = types.ModuleType("fastapi")

        class _HTTPException(Exception):
            def __init__(self, status_code: int, detail: str = "") -> None:
                super().__init__(detail)
                self.status_code = status_code
                self.detail = detail

        stub.Header = lambda default="": default
        stub.HTTPException = _HTTPException
        stub.Request = object
        sys.modules["fastapi"] = stub
        try:
            from services.common import auth

            return auth
        finally:
            sys.modules.pop("fastapi", None)


def _assert_strict_protected_owner_dacl(path: Path) -> None:
    """Independently verify via advapi32.GetSecurityInfo that path has strict owner-only DACL."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _ACL_SIZE_INFORMATION = 2
    _OPEN_EXISTING = 3
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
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

    assert path.exists(), f"Expected file to exist: {path}"
    handle = kernel32.CreateFileW(
        str(path),
        _READ_CONTROL,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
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
        assert rc == 0, f"GetSecurityInfo failed for {path}: winerror={rc}"
        control = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        assert advapi32.GetSecurityDescriptorControl(
            sd, ctypes.byref(control), ctypes.byref(revision)
        )
        assert control.value & 0x0004, f"{path}: SE_DACL_PRESENT missing"
        assert control.value & 0x1000, f"{path}: SE_DACL_PROTECTED missing"
        assert dacl_ptr.value, f"{path}: NULL DACL"

        owner_sid = ctypes.string_at(owner_ptr, advapi32.GetLengthSid(owner_ptr))
        me = current_user_sid()
        assert owner_sid == me, f"{path}: owner SID mismatch"

        info = _ACL_SIZE_INFO()
        assert advapi32.GetAclInformation(
            dacl_ptr, ctypes.byref(info), ctypes.sizeof(info), _ACL_SIZE_INFORMATION
        )
        assert info.AceCount == 1, f"{path}: expected single ACE, got {info.AceCount}"

        ace_ptr = ctypes.c_void_p()
        assert advapi32.GetAce(dacl_ptr, 0, ctypes.byref(ace_ptr))
        hdr = ctypes.cast(ace_ptr, ctypes.POINTER(_ACE_HEADER)).contents
        assert hdr.AceType == 0, f"{path}: expected ACCESS_ALLOWED_ACE_TYPE"
        assert hdr.AceFlags == 0, f"{path}: expected zero ACE flags/inheritance, got {hdr.AceFlags}"

        ace_sid_ptr = ctypes.c_void_p(ace_ptr.value + 8)
        ace_sid = ctypes.string_at(ace_sid_ptr, advapi32.GetLengthSid(ace_sid_ptr))
        assert ace_sid == me, f"{path}: ACE SID is not current user"

        for sddl in ("S-1-1-0", "S-1-5-32-545", "S-1-5-11", "S-1-15-2-1", "S-1-15-2-2"):
            assert ace_sid != sddl_bytes(sddl), f"{path}: forbidden SID {sddl} present"
    finally:
        if sd.value:
            kernel32.LocalFree(sd)
        kernel32.CloseHandle(handle)


def test_service_tokens_json_format_and_protected_dacl(tmp_path: Path) -> None:
    auth = _load_auth_module()
    data_dir = tmp_path / "data"
    store = auth.ServiceTokenStore(data_dir)
    tokens = store.load_or_create()

    tokens_path = data_dir / "service-tokens.json"
    raw = json.loads(tokens_path.read_text(encoding="utf-8"))
    for role in auth.DEFAULT_ROLES:
        assert role in raw
        assert raw[role] == tokens[role]
        assert len(raw[role]) >= 24
    assert raw["owner_epoch"] == 1
    assert raw["rotated_at"] is None

    _assert_strict_protected_owner_dacl(tokens_path)
    _assert_strict_protected_owner_dacl(data_dir / ".service-tokens.lock")

    # Rotate owner token and verify atomic replacement preserves PROTECTED_DACL.
    rotated = store.rotate_owner(expected_owner_epoch=1)
    assert rotated["status"] == "rotated"
    assert rotated["owner_epoch"] == 2
    reloaded = store.load()
    assert reloaded.owner_epoch == 2
    assert reloaded["owner"] != tokens["owner"]
    _assert_strict_protected_owner_dacl(tokens_path)


def test_providers_env_format_and_protected_dacl(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env_path = tmp_path / "config" / "providers.env"
    store = CustomProvidersEnvStore(env_path, workspace=workspace)

    snap1 = store.add_profile(
        name="Local Lab",
        base_url="http://127.0.0.1:1234",
        api_key="sk-synthetic-provider-key-0001",
        selected_model="qwen2.5-7b",
    )
    assert snap1["revision"] == 1
    assert snap1["created_profile_id"] == "p01"

    snap2 = store.bind_role_model(
        role="agent",
        profile_id="p01",
        model_id="qwen2.5-7b",
        expected_revision=1,
    )
    assert snap2["revision"] == 2

    env_text = env_path.read_text(encoding="utf-8")
    assert "KINAIYA_CUSTOM_PROVIDER_IDS=p01" in env_text
    assert "KINAIYA_CUSTOM_PROVIDER_REVISION=2" in env_text
    assert 'KINAIYA_PROVIDER_P01_NAME="Local Lab"' in env_text
    assert 'KINAIYA_PROVIDER_P01_BASE_URL="http://127.0.0.1:1234/v1"' in env_text
    assert 'KINAIYA_PROVIDER_P01_API_KEY="sk-synthetic-provider-key-0001"' in env_text
    assert 'KINAIYA_CUSTOM_ROLE_AGENT="p01:qwen2.5-7b"' in env_text

    _assert_strict_protected_owner_dacl(env_path)
    _assert_strict_protected_owner_dacl(env_path.parent / f".{env_path.name}.lock")


def test_sqlite_vault_catalog_format_and_protected_dacl_incl_wal_shm(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    db_path = tmp_path / "data" / "provider-catalog.sqlite"

    catalog = ProviderCatalog(db_path, workspace)
    try:
        catalog.db.execute("PRAGMA journal_mode=WAL")
        receipt1 = catalog.change(
            ProviderChange(
                schema_version="1.0",
                expected_revision=0,
                idempotency_key="cred-import-1",
                operation="credential_import",
                credential_id="synthetic-cloud-key",
                key="sk-synthetic-vault-secret-9876543210",
            )
        )
        assert receipt1["status"] == "catalog_saved"
        cred_gen = receipt1["result"]["generation"]

        receipt2 = catalog.change(
            ProviderChange(
                schema_version="1.0",
                expected_revision=1,
                idempotency_key="profile-upsert-1",
                operation="profile_upsert",
                profile_id="local-compatible",
                label="Local Compatible",
                config={
                    "kind": "compatible",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "qwen2.5:7b",
                    "allow_cloud": False,
                    "credential": {"id": "synthetic-cloud-key", "generation": cred_gen},
                },
            )
        )
        assert receipt2["revision"] == 2

        harden_sqlite_siblings(db_path)

        snap = catalog.snapshot()
        assert snap["revision"] == 2
        assert len(snap["credentials"]) == 1
        assert snap["credentials"][0]["id"] == "synthetic-cloud-key"
        assert snap["credentials"][0]["generation"] == cred_gen
        assert len(snap["profiles"]) == 1
        assert snap["profiles"][0]["id"] == "local-compatible"
        assert (
            catalog.credential("synthetic-cloud-key", cred_gen)
            == "sk-synthetic-vault-secret-9876543210"
        )
    finally:
        catalog.close()

    # Reopen via open_protected_sqlite in WAL mode and verify siblings are protected too.
    reopened = open_protected_sqlite(db_path, workspace)
    try:
        reopened.execute("PRAGMA journal_mode=WAL")
        with reopened:
            reopened.execute("UPDATE catalog SET revision = revision WHERE id = 1")
        harden_sqlite_siblings(db_path)

        wal_path = Path(f"{db_path}-wal")
        shm_path = Path(f"{db_path}-shm")
        assert wal_path.exists()
        assert shm_path.exists()
        _assert_strict_protected_owner_dacl(db_path)
        _assert_strict_protected_owner_dacl(wal_path)
        _assert_strict_protected_owner_dacl(shm_path)
    finally:
        reopened.close()

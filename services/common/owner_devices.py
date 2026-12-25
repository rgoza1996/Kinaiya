"""Pair a new owner device with a short single-use code; list, renew and revoke devices.

The owner bearer never leaves the host. A paired device holds one revocable
credential, stored here only as a digest, and exchanges it for short sessions
that stop working as soon as the device is revoked.
"""

from __future__ import annotations

import hashlib
import math
import secrets
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from services.common.auth import (
    CredentialRotationConflict,
    _read_validated_tokens,
    _store_lock,
)
from services.common.owner_signin import (
    DeviceRefreshTokenManager,
    LocalSignInDenied,
    LocalSignInError,
    SessionTokenManager,
    StorageUnavailable,
    _read_private_json,
    _write_private_json,
)

PAIRING_CODE_FILE_NAME = "owner-pairing-code.json"
PAIRING_CODE_TTL_S = 300.0
# No 0/O, 1/I/L: the code is read from one screen and typed on another.
PAIRING_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
PAIRING_CODE_LENGTH = 8
# About 39 random bits, so the attempt limit is what makes guessing hopeless.
MAX_PAIRING_ATTEMPTS = 5
LOCK_WAIT_S = 2.0


class OwnerDevices:
    def __init__(self, data_dir: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.sessions = SessionTokenManager(data_dir, clock=clock)
        self.devices = DeviceRefreshTokenManager(data_dir, clock=clock)
        self.directory, self.tokens_path = self.sessions.directory, self.sessions.tokens_path
        self.code_path = self.directory / PAIRING_CODE_FILE_NAME
        self.clock = clock

    @contextmanager
    def _owner(self):
        """Hold the credential lock and yield the current (epoch, owner digest)."""
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            lock = _store_lock(self.directory)
            try:
                lock.__enter__()
                break
            except CredentialRotationConflict:
                # The lock is held only for short file updates, never for I/O to a client.
                if time.monotonic() >= deadline:
                    raise StorageUnavailable("Credential storage is busy; try again") from None
                time.sleep(0.02)
        try:
            tokens = _read_validated_tokens(self.tokens_path)
            yield tokens.owner_epoch, hashlib.sha256(tokens["owner"].encode()).hexdigest()
        except LocalSignInError:
            raise
        except (OSError, ValueError):
            # Never repair or reset a damaged credential store from a request.
            raise StorageUnavailable("Private credential storage is unavailable") from None
        finally:
            lock.__exit__(None, None, None)

    def issue_code(self) -> dict[str, Any]:
        """Replace any pending code. The raw code is returned once and never stored."""
        code = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_CODE_LENGTH))
        with self._owner() as (epoch, owner_sha):
            expires_at = math.floor(self.clock() + PAIRING_CODE_TTL_S)
            _write_private_json(
                self.code_path,
                {
                    "schema_version": 1,
                    "code_sha256": hashlib.sha256(code.encode()).hexdigest(),
                    "owner_epoch": epoch,
                    "owner_token_sha256": owner_sha,
                    "expires_at": expires_at,
                    "attempts": 0,
                },
            )
        return {"pairing_code": f"{code[:4]}-{code[4:]}", "expires_at": expires_at}

    def redeem(self, code: str, device_name: str) -> dict[str, Any]:
        # One message for every refusal: do not say whether a code is pending.
        refused = LocalSignInDenied("Pairing code is wrong, used or expired. Create a new code.")
        candidate = "".join(c for c in code.upper() if c not in " -")
        with self._owner() as (epoch, owner_sha):
            try:
                pending = _read_private_json(self.code_path, label="Owner pairing code")
            except FileNotFoundError:
                raise refused from None
            attempts = pending.get("attempts")
            expires_at = pending.get("expires_at")
            if (
                type(attempts) is not int
                or type(expires_at) is not int
                or attempts >= MAX_PAIRING_ATTEMPTS
                or self.clock() >= expires_at
                or pending.get("owner_epoch") != epoch
                or pending.get("owner_token_sha256") != owner_sha
            ):
                self.code_path.unlink(missing_ok=True)
                raise refused
            if not secrets.compare_digest(
                str(pending.get("code_sha256")),
                hashlib.sha256(candidate.encode()).hexdigest(),
            ):
                # Count the failure durably before answering, across host restarts.
                _write_private_json(self.code_path, {**pending, "attempts": attempts + 1})
                raise refused
            # Consume before issuing: a failure later costs a new code, never a replay.
            self.code_path.unlink()
            device = self.devices.issue_refresh_token(owner_epoch=epoch, device_label=device_name)
            return {
                "refresh_token": device["refresh_token"],
                **self._session(device["device_id"], device["expires_at"], epoch, owner_sha),
            }

    def renew(self, refresh_token: str) -> dict[str, Any]:
        with self._owner() as (epoch, owner_sha):
            device_id, expires_at = self.devices.touch_refresh_token(
                refresh_token, current_owner_epoch=epoch
            )
            return self._session(device_id, expires_at, epoch, owner_sha)

    def _session(self, device_id, device_expires_at, epoch, owner_sha) -> dict[str, Any]:
        issued = self.sessions.issue_session_token(
            host_generation=None,
            owner_epoch=epoch,
            owner_token_sha256=owner_sha,
            device_id=device_id,
        )
        return {
            "device_id": device_id,
            "session_token": issued["session_token"],
            "expires_at": math.floor(issued["expires_at"]),
            "refresh_expires_at": math.floor(device_expires_at),
        }

    def list(self) -> list[dict[str, Any]]:
        with self._owner() as (epoch, _):
            return [
                {
                    "device_id": device_id,
                    "device_name": str(record.get("device_label", ""))[:120],
                    "created_at": math.floor(record.get("created_at", 0)),
                    "last_used_at": (
                        math.floor(record["last_exchanged_at"])
                        if "last_exchanged_at" in record
                        else None
                    ),
                    "expires_at": math.floor(record["expires_at"]),
                }
                for device_id, record in sorted(
                    self.devices.active_devices(epoch).items(),
                    key=lambda item: -float(item[1].get("created_at", 0)),
                )
            ]

    def revoke(self, device_id: str) -> bool:
        """Idempotent. Sessions of this device fail on their next authentication."""
        with self._owner() as (epoch, _):
            return self.devices.revoke(device_id, owner_epoch=epoch)

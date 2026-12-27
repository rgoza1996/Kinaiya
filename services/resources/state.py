"""Small owner-owned durable policy record; never stores credentials or argv."""

import json
import os
import secrets
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from core.platform.fs import (
    atomic_replace,
    fsync_dir,
    open_dir_nofollow,
    open_nofollow,
    unlink_nofollow,
)
from core.platform.locking import lock_fd, unlock_fd
from core.platform.security import ensure_owner_dir, harden_owner_only, verify_owner_only

PROFILES = ("conversation_priority", "local_work_priority", "local_only", "configured_hybrid")


class ResourceRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(default=0, ge=0)
    profile: Literal[
        "conversation_priority", "local_work_priority", "local_only", "configured_hybrid"
    ] = "conversation_priority"
    phase: Literal[
        "initializing",
        "ready",
        "quiescing",
        "unloading",
        "local_work",
        "restoring",
        "off",
        "failed",
    ] = "initializing"
    desired_converse: bool = True
    owner_intent_revision: int = Field(default=0, ge=0, le=(1 << 63) - 1)
    lease_id: str | None = None
    lease_task_id: str | None = Field(default=None, max_length=128)
    required_bytes: int = Field(default=0, ge=0, le=1 << 46)
    restore_bytes: int = Field(default=0, ge=0, le=1 << 46)
    required_gpu_bytes: int = Field(default=0, ge=0, le=1 << 46)
    restore_gpu_bytes: int = Field(default=0, ge=0, le=1 << 46)
    reason: str = Field(default="", max_length=160)


def read_record(path: Path, default: ResourceRecord | None = None) -> ResourceRecord:
    try:
        fd = open_nofollow(path, os.O_RDONLY, share_for_replace=True)
    except FileNotFoundError:
        if default is None:
            raise
        return default.model_copy(deep=True)
    try:
        verify_owner_only(fd, is_dir=False, label="Resource policy")
        raw = os.read(fd, 16385)
        if len(raw) > 16384:
            raise ValueError("Resource policy exceeds its bound")
        return ResourceRecord.model_validate(json.loads(raw))
    finally:
        os.close(fd)


class ResourceState:
    def __init__(self, path: Path, *, profile="conversation_priority"):
        self.path = Path(path)
        ensure_owner_dir(self.path.parent)
        self._dir = open_dir_nofollow(self.path.parent)
        try:
            created_lock = False
            try:
                self._lock = open_nofollow(
                    "resources.lock",
                    os.O_RDWR | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=self._dir,
                )
                created_lock = True
            except FileExistsError:
                self._lock = open_nofollow(
                    "resources.lock",
                    os.O_RDWR,
                    0o600,
                    dir_fd=self._dir,
                )
            if created_lock:
                harden_owner_only(self._lock, is_dir=False)
            verify_owner_only(self._lock, is_dir=False, label="Resource controller lock")
            lock_fd(self._lock, exclusive=True, nonblocking=True)
            self.record = read_record(self.path, ResourceRecord(profile=profile))
        except BaseException:
            self.close()
            raise

    def save(self, **changes):
        candidate = ResourceRecord.model_validate(
            {**self.record.model_dump(), **changes, "revision": self.record.revision + 1}
        )
        payload = candidate.model_dump_json().encode()
        name = ".resources-" + secrets.token_hex(16)
        fd = open_nofollow(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=self._dir,
        )
        try:
            harden_owner_only(fd, is_dir=False)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            atomic_replace(name, self.path.name, src_dir_fd=self._dir, dst_dir_fd=self._dir)
            fsync_dir(self._dir)
            self.record = candidate
        finally:
            try:
                unlink_nofollow(name, dir_fd=self._dir)
            except FileNotFoundError:
                pass
        return candidate

    def close(self):
        lock_fd_val = getattr(self, "_lock", None)
        if lock_fd_val is not None:
            try:
                unlock_fd(lock_fd_val)
            except OSError:
                pass
        for name in ("_lock", "_dir"):
            fd = getattr(self, name, None)
            if fd is not None:
                os.close(fd)
                setattr(self, name, None)

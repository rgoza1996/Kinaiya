"""One durable owner choice, independent of temporary worker availability.

Both native owner-control paths use this small record. Writes hold a nonblocking
file lock only for the atomic update, never for model loading or network I/O.
"""

import json
import os
import secrets
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from core.platform.fs import (
    atomic_replace,
    fsync_dir,
    has_reparse_point_ancestor,
    is_reparse_point,
    open_dir_nofollow,
    open_nofollow,
)
from core.platform.locking import lock_fd, unlock_fd
from core.platform.security import (
    SecurityBoundaryError,
    ensure_owner_dir,
    harden_owner_only,
    verify_owner_only,
)

_MAX_BYTES = 4096
_MAX_REVISION = (1 << 63) - 1


@dataclass(frozen=True)
class IntentRecord:
    enabled: bool
    revision: int

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.revision) is not int:
            raise TypeError("Owner intent requires a boolean and an integer revision")
        if not 0 <= self.revision <= _MAX_REVISION:
            raise OverflowError("Owner intent revision is outside its bound")


class OwnerIntentConflict(ValueError):
    def __init__(self, observed: IntentRecord):
        super().__init__("Owner intent revision conflict")
        self.observed = observed


def _private_file(fd):
    try:
        verify_owner_only(fd, is_dir=False, label="Owner intent")
    except SecurityBoundaryError as exc:
        raise ValueError("Owner intent requires owner-only regular files") from exc
    return os.fstat(fd)


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate owner intent field")
        result[key] = value
    return result


class ConverseIntent:
    def __init__(self, path: Path | None = None, *, initial_enabled=True):
        if type(initial_enabled) is not bool:
            raise TypeError("Initial owner intent must be a boolean")
        self.path = Path(path) if path is not None else None
        self._record = IntentRecord(initial_enabled, 0)
        if self.path is not None:
            if sys.platform == "win32":
                if not is_reparse_point(self.path.parent) and not has_reparse_point_ancestor(
                    self.path.parent
                ):
                    ensure_owner_dir(self.path.parent)
            elif not os.path.lexists(self.path.parent):
                ensure_owner_dir(self.path.parent)
            with self._locked() as directory:
                try:
                    self._read(directory)
                except FileNotFoundError:
                    self._write(directory, self._record)

    @contextmanager
    def _directory(self):
        fd = open_dir_nofollow(self.path.parent)
        try:
            try:
                verify_owner_only(fd, is_dir=True, label="Owner intent directory")
            except SecurityBoundaryError as exc:
                raise ValueError(
                    "Owner intent directory must be owned and not writable by others"
                ) from exc
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def _locked(self):
        with self._directory() as directory:
            created = False
            try:
                fd = open_nofollow(
                    self.path.name + ".lock",
                    os.O_RDWR | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=directory,
                )
                created = True
            except FileExistsError:
                fd = open_nofollow(
                    self.path.name + ".lock",
                    os.O_RDWR,
                    0o600,
                    dir_fd=directory,
                )
            try:
                if created:
                    harden_owner_only(fd, is_dir=False)
                _private_file(fd)
                lock_fd(fd, exclusive=True, nonblocking=True)
                try:
                    # Closing the descriptor releases the per-write lock on every path.
                    yield directory
                finally:
                    try:
                        unlock_fd(fd)
                    except OSError:
                        pass
            finally:
                os.close(fd)

    def _read(self, directory):
        fd = open_nofollow(
            self.path.name,
            os.O_RDONLY,
            dir_fd=directory,
            share_for_replace=True,
        )
        try:
            info = _private_file(fd)
            if info.st_size > _MAX_BYTES:
                raise ValueError("Owner intent exceeds its size bound")
            raw = bytearray()
            while len(raw) <= _MAX_BYTES:
                chunk = os.read(fd, _MAX_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > _MAX_BYTES:
                raise ValueError("Owner intent exceeds its size bound")
            try:
                value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
                if not isinstance(value, dict) or set(value) != {"enabled", "revision"}:
                    raise ValueError("Unexpected owner intent fields")
                return IntentRecord(**value)
            except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                raise ValueError("Invalid owner intent record") from exc
        finally:
            os.close(fd)

    def _write(self, directory, record):
        from core.platform.fs import unlink_nofollow

        name = ".converse-intent-" + secrets.token_hex(16)
        fd = open_nofollow(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
            dir_fd=directory,
        )
        try:
            harden_owner_only(fd, is_dir=False)
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(record.__dict__, separators=(",", ":")).encode())
                stream.flush()
                os.fsync(stream.fileno())
            atomic_replace(name, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
            fsync_dir(directory)
        finally:
            try:
                unlink_nofollow(name, dir_fd=directory)
            except FileNotFoundError:
                pass

    def read(self):
        if self.path is None:
            return self._record
        with self._directory() as directory:
            return self._read(directory)

    def set(self, enabled, *, expected_revision=None):
        if type(enabled) is not bool:
            raise TypeError("Owner intent must be a boolean")
        if expected_revision is not None:
            if type(expected_revision) is not int:
                raise TypeError("Owner intent revision must be an integer")
            if not 0 <= expected_revision <= _MAX_REVISION:
                raise OverflowError("Owner intent revision is outside its bound")
        if self.path is None:
            if expected_revision is not None and expected_revision != self._record.revision:
                raise OwnerIntentConflict(self._record)
            self._record = IntentRecord(enabled, self._record.revision + 1)
            return self._record
        with self._locked() as directory:
            current = self._read(directory)
            if expected_revision is not None and expected_revision != current.revision:
                raise OwnerIntentConflict(current)
            candidate = IntentRecord(enabled, current.revision + 1)
            self._write(directory, candidate)
            return candidate

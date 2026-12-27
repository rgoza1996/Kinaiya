"""Pinned local Whistle inputs; importing this module never loads native code."""

import hashlib
import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from core.platform.security import ensure_owner_dir, harden_owner_only

MANIFEST = json.loads(Path(__file__).with_name("whistle_manifest.json").read_text())
PROFILE = MANIFEST["profile"]


def outside_workspace(path, workspace):
    path = Path(path)
    if sys.platform == "win32":
        from packages.providers.whistle_ipc import resolve_sandbox_path

        ws_resolved = resolve_sandbox_path(workspace, strict=False)
        if not path.is_absolute() or any(c in str(path) for c in "\0\r\n"):
            raise ValueError("Whistle inputs require absolute owner paths")
        locations = (path, resolve_sandbox_path(path, strict=True))
    else:
        ws_resolved = Path(workspace).resolve()
        if not path.is_absolute() or any(c in str(path) for c in "\0\r\n"):
            raise ValueError("Whistle inputs require absolute owner paths")
        locations = (path, path.resolve(strict=True))
    for location in locations:
        if (
            location == ws_resolved
            or location.is_relative_to(ws_resolved)
            or ws_resolved.is_relative_to(location)
        ):
            raise ValueError("Whistle inputs must be outside the Agent workspace")
    return path


@contextmanager
def sealed_asset(path, pin, workspace, *, stage_root=None):
    """Hash the exact copied bytes and seal them before CDLL/model consumption.

    A later owner write/rename cannot change the validated native inputs. Hashes
    identify pinned artifacts; they do not establish a binary's source provenance.
    """
    path = outside_workspace(path, workspace)
    if sys.platform == "win32":
        from packages.providers.whistle_ipc import (
            current_appcontainer_sid,
            open_sandbox_nofollow,
            verify_sandbox_acl,
        )

        source = open_sandbox_nofollow(path, os.O_RDONLY, share_for_replace=True)
        ac_sid = current_appcontainer_sid()
        base_dir = Path(stage_root) if stage_root is not None else None
        if base_dir is not None:
            outside_workspace(base_dir, workspace)
        if ac_sid is not None:
            parent_dir = base_dir if base_dir is not None else Path(tempfile.gettempdir())
            stage_dir = parent_dir / f"kinaiya-asset-{secrets.token_hex(8)}"
            os.mkdir(stage_dir)
        else:
            stage_dir = Path(tempfile.mkdtemp(prefix="kinaiya-asset-", dir=base_dir))
        stage_file = stage_dir / "asset.bin"
        pin_fd = None
        try:
            outside_workspace(stage_dir, workspace)
            if ac_sid is not None:
                verify_sandbox_acl(
                    stage_dir, is_dir=True, allowed_sids=(ac_sid,), label=str(stage_dir)
                )
            else:
                ensure_owner_dir(stage_dir)
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode) or info.st_size != pin["bytes"]:
                raise ValueError("Whistle artifact size/type mismatch")
            dst_fd = open_sandbox_nofollow(
                stage_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, share_for_replace=True
            )
            try:
                if ac_sid is not None:
                    verify_sandbox_acl(
                        dst_fd, is_dir=False, allowed_sids=(ac_sid,), label=str(stage_file)
                    )
                else:
                    harden_owner_only(dst_fd, is_dir=False)
                digest, count = hashlib.sha256(), 0
                while chunk := os.read(source, 1024 * 1024):
                    count += len(chunk)
                    if count > pin["bytes"]:
                        raise ValueError("Whistle artifact changed during validation")
                    digest.update(chunk)
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(dst_fd, view) :]
                if count != pin["bytes"] or digest.hexdigest() != pin["sha256"]:
                    raise ValueError("Whistle artifact digest mismatch")
                os.fsync(dst_fd)
            finally:
                os.close(dst_fd)
            pin_fd = open_sandbox_nofollow(stage_file, os.O_RDONLY, share_for_replace=False)
            yield pin_fd
        finally:
            os.close(source)
            if pin_fd is not None:
                os.close(pin_fd)
            shutil.rmtree(stage_dir, ignore_errors=True)
        return

    import fcntl

    source = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    target = None
    try:
        info = os.fstat(source)
        if not stat.S_ISREG(info.st_mode) or info.st_size != pin["bytes"]:
            raise ValueError("Whistle artifact size/type mismatch")
        outside_workspace(os.readlink(f"/proc/self/fd/{source}"), workspace)
        target = os.memfd_create("whistle-pinned-input", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        digest, count = hashlib.sha256(), 0
        while chunk := os.read(source, 1024 * 1024):
            count += len(chunk)
            if count > pin["bytes"]:
                raise ValueError("Whistle artifact changed during validation")
            digest.update(chunk)
            view = memoryview(chunk)
            while view:
                view = view[os.write(target, view) :]
        if count != pin["bytes"] or digest.hexdigest() != pin["sha256"]:
            raise ValueError("Whistle artifact digest mismatch")
        fcntl.fcntl(
            target,
            fcntl.F_ADD_SEALS,
            fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL,
        )
        os.lseek(target, 0, os.SEEK_SET)
        yield target
    finally:
        os.close(source)
        if target is not None:
            os.close(target)


def validate_assets(weights, library, workspace):
    for path, name in ((weights, "weights"), (library, "library")):
        with sealed_asset(path, MANIFEST[name], workspace):
            pass

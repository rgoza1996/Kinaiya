"""Conservative per-user Linux and Windows 11 installation. No runtime dependencies at import time."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import uuid
import zipfile
import zlib
from contextlib import contextmanager, redirect_stdout
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlsplit

from core.platform.fs import atomic_replace, is_reparse_point, open_nofollow
from core.platform.locking import lock_fd, unlock_fd
from core.platform.security import (
    SecurityBoundaryError,
    ensure_owner_dir,
    harden_owner_only,
    is_upgradeable_owner_fd,
    verify_owner_only,
)

IS_WINDOWS = sys.platform == "win32"
WINDOWS_BUILD_MIN = 22000
CURRENT_POINTER_FILENAME = "current.json"
UNINSTALL_FINALIZE_FILENAME = ".uninstall-finalize.json"
MIN_BUBBLEWRAP_VERSION = (0, 6, 1)
MIN_LIBSECCOMP_VERSION = (2, 5)
DEFAULT_DPKG_STATUS_PATH = Path("/var/lib/dpkg/status")
APT_STRICT_OPTIONS: tuple[str, ...] = (
    "--no-upgrade",
    "--no-remove",
    "-o",
    "APT::Get::Upgrade=false",
    "-o",
    "APT::Get::Remove=false",
    "-o",
    "APT::Get::Allow-Downgrades=false",
)
_REAL_SUBPROCESS_RUN = subprocess.run
_APT_PKG_NAME_RE = re.compile(r"[a-z0-9][a-z0-9.+-]*(?::[a-z0-9]+)?")
_APT_VERSION_RE = re.compile(r"[0-9][A-Za-z0-9.+:~-]*")
_APT_SUMMARY_RE = re.compile(
    r"^(?P<upgraded>\d+)\s+upgraded,\s+"
    r"(?P<newly_installed>\d+)\s+newly installed,"
    r"(?:\s+(?P<downgraded>\d+)\s+downgraded,)?"
    r"\s+(?P<to_remove>\d+)\s+to remove\s+and\s+"
    r"(?P<not_upgraded>\d+)\s+not upgraded\."
)
_APT_INST_RE = re.compile(
    r"^Inst\s+"
    r"(?P<pkg>[a-z0-9][a-z0-9.+-]*(?::[a-z0-9]+)?)"
    r"(?:\s+\[(?P<old_ver>[^\]]*)\])?"
    r"\s+\((?P<new_ver>[0-9][A-Za-z0-9.+:~-]*)(?:\s+[^\)]*)?\)"
    r"(?:\s*(?P<trailing>\[.*\]))?\s*$"
)
_APT_CONF_RE = re.compile(
    r"^Conf\s+"
    r"(?P<pkg>[a-z0-9][a-z0-9.+-]*(?::[a-z0-9]+)?)"
    r"\s+\((?P<new_ver>[0-9][A-Za-z0-9.+:~-]*)(?:\s+[^\)]*)?\)"
    r"(?:\s*(?P<trailing>\[.*\]))?\s*$"
)
_APT_REMV_RE = re.compile(
    r"^(?:Remv|Purg)\s+"
    r"(?P<pkg>\S+)"
    r"(?:\s+\[(?P<old_ver>[^\]]*)\])?"
    r"(?:\s*(?P<trailing>\[.*\]))?\s*$"
)
_APT_SKIP_INSTALLED_RE = re.compile(
    r"^(?:Skipping\s+(?P<skip_pkg>[a-z0-9][a-z0-9.+-]*(?::[a-z0-9]+)?),\s+it is already installed|"
    r"(?P<newest_pkg>[a-z0-9][a-z0-9.+-]*(?::[a-z0-9]+)?)\s+is already the newest version)"
)


def _parse_version_tuple(raw: str | None) -> tuple[int, ...] | None:
    if not raw or not isinstance(raw, str):
        return None
    match = re.search(r"(\d+(?:\.\d+)+)", raw)
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _deb_char_order(ch: str) -> int:
    if ch == "~":
        return -1
    if not ch:
        return 0
    if ch.isalpha():
        return ord(ch)
    return ord(ch) + 256


def _compare_deb_part(left: str, right: str) -> int:
    i, j = 0, 0
    while i < len(left) or j < len(right):
        while (i < len(left) and not left[i].isdigit()) or (
            j < len(right) and not right[j].isdigit()
        ):
            lc = left[i] if i < len(left) and not left[i].isdigit() else ""
            rc = right[j] if j < len(right) and not right[j].isdigit() else ""
            if lc != rc:
                return -1 if _deb_char_order(lc) < _deb_char_order(rc) else 1
            if lc:
                i += 1
            if rc:
                j += 1
        i_start, j_start = i, j
        while i < len(left) and left[i].isdigit():
            i += 1
        while j < len(right) and right[j].isdigit():
            j += 1
        l_num = int(left[i_start:i] or "0")
        r_num = int(right[j_start:j] or "0")
        if l_num != r_num:
            return -1 if l_num < r_num else 1
    return 0


def _split_deb_version(version: str) -> tuple[int, str, str]:
    rest = version.strip()
    if ":" in rest:
        epoch_str, rest = rest.split(":", 1)
        epoch = int(epoch_str) if epoch_str.isdigit() else 0
    else:
        epoch = 0
    if "-" in rest:
        upstream, revision = rest.rsplit("-", 1)
    else:
        upstream, revision = rest, ""
    return epoch, upstream, revision


def _compare_deb_versions(left: str, right: str) -> int:
    l_epoch, l_up, l_rev = _split_deb_version(left)
    r_epoch, r_up, r_rev = _split_deb_version(right)
    if l_epoch != r_epoch:
        return -1 if l_epoch < r_epoch else 1
    up_cmp = _compare_deb_part(l_up, r_up)
    if up_cmp != 0:
        return up_cmp
    return _compare_deb_part(l_rev, r_rev)


def _validate_apt_package_spec(
    spec: str, *, allow_version_pin: bool = False
) -> tuple[str, str | None]:
    if not isinstance(spec, str) or not spec:
        raise InstallError(f"Refusing invalid system dependency name: {spec!r}")
    if allow_version_pin and "=" in spec:
        pkg, ver = spec.split("=", 1)
        if not _APT_PKG_NAME_RE.fullmatch(pkg) or not _APT_VERSION_RE.fullmatch(ver):
            raise InstallError(f"Refusing invalid system dependency pin: {spec!r}")
        return pkg, ver
    if not _APT_PKG_NAME_RE.fullmatch(spec):
        raise InstallError(f"Refusing invalid system dependency name: {spec!r}")
    return spec, None


def _resolve_dpkg_status_path(
    status_path: Path | None = None, *, env: dict[str, str] | None = None
) -> Path | None:
    if status_path is not None:
        return Path(status_path)
    active_env = os.environ if env is None else env
    apt_config = active_env.get("APT_CONFIG")
    if apt_config:
        try:
            cfg_text = Path(apt_config).read_text(encoding="utf-8", errors="replace")
        except OSError:
            cfg_text = ""
        status_match = re.search(r'Dir::State::status\s+"([^"]+)"\s*;', cfg_text)
        if status_match:
            raw_status = Path(status_match.group(1))
            if raw_status.is_absolute():
                return raw_status
            dir_match = re.search(r'Dir\s+"([^"]+)"\s*;', cfg_text)
            base_dir = Path(dir_match.group(1)) if dir_match else Path(apt_config).parent
            return base_dir / raw_status
    return DEFAULT_DPKG_STATUS_PATH


def installed_packages_snapshot(
    status_path: Path | None = None, *, env: dict[str, str] | None = None
) -> dict[str, str]:
    resolved = _resolve_dpkg_status_path(status_path, env=env)
    if resolved is None:
        return {}
    try:
        text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    snapshot: dict[str, str] = {}
    for stanza in text.split("\n\n"):
        fields: dict[str, str] = {}
        for line in stanza.splitlines():
            if ":" in line and not line[:1].isspace():
                key, val = line.split(":", 1)
                fields[key.strip()] = val.strip()
        pkg = fields.get("Package")
        ver = fields.get("Version")
        status_tokens = fields.get("Status", "").split()
        is_present = "installed" in status_tokens or (
            len(status_tokens) >= 3 and status_tokens[2] not in {"not-installed", "config-files"}
        )
        if pkg and ver and is_present:
            snapshot[pkg] = ver
            arch = fields.get("Architecture")
            if arch:
                snapshot[f"{pkg}:{arch}"] = ver
    return snapshot


def installed_package_version(
    package: str, status_path: Path = DEFAULT_DPKG_STATUS_PATH
) -> str | None:
    return installed_packages_snapshot(status_path).get(package)


def _venv_available() -> bool:
    try:
        import ensurepip  # noqa: F401
        import venv  # noqa: F401
    except ImportError:
        return False
    return True


def _is_windows_admin() -> bool:
    if not IS_WINDOWS:
        return False
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    advapi32.CheckTokenMembership.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.CheckTokenMembership.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    admin_sid = ctypes.c_void_p()
    if not advapi32.ConvertStringSidToSidW("S-1-5-32-544", ctypes.byref(admin_sid)):
        return False
    try:
        is_member = wintypes.BOOL(0)
        if not advapi32.CheckTokenMembership(None, admin_sid, ctypes.byref(is_member)):
            return False
        return bool(is_member.value)
    finally:
        kernel32.LocalFree(admin_sid)


def _is_windowsapps_python(exe_path: Path | str) -> bool:
    p = Path(exe_path)
    return "windowsapps" in str(p).lower() or is_reparse_point(p)


def missing_system_dependencies() -> list[str]:
    if IS_WINDOWS:
        return (
            [] if _venv_available() else [f"python{sys.version_info[0]}.{sys.version_info[1]}-venv"]
        )

    import ctypes.util

    missing: list[str] = []
    if shutil.which("bwrap") is None:
        missing.append("bubblewrap")
    if ctypes.util.find_library("seccomp") is None:
        missing.append("libseccomp2")
    if not _venv_available():
        missing.append(f"python{sys.version_info[0]}.{sys.version_info[1]}-venv")
    return missing


def apt_simulation_command(packages: list[str] | tuple[str, ...]) -> list[str]:
    if not packages:
        raise InstallError("Refusing empty apt simulation package list")
    for pkg in packages:
        _validate_apt_package_spec(pkg, allow_version_pin=True)
    return ["apt-get", "-s", *APT_STRICT_OPTIONS, "-y", "install", "--", *packages]


def dependency_install_command(missing: list[str] | tuple[str, ...]) -> list[str]:
    for pkg in missing:
        _validate_apt_package_spec(pkg, allow_version_pin=True)
    return ["sudo", "apt-get", "install", *APT_STRICT_OPTIONS, "-y", "--", *missing]


def parse_apt_simulation_output(
    stdout: str,
    stderr: str = "",
    *,
    returncode: int = 0,
    requested_packages: list[str] | tuple[str, ...] = (),
    installed_snapshot: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Parse `apt-get -s` output and refuse any upgrade, downgrade, or removal of existing packages."""
    snapshot = dict(installed_snapshot or {})
    upgrades: list[str] = []
    removals: list[str] = []
    downgrades: list[str] = []
    already_installed: list[str] = []
    broken: list[str] = []
    new_installs: list[tuple[str, str]] = []
    configured: dict[str, str] = {}
    summary: dict[str, int] | None = None

    section: str | None = None
    section_upgrades: list[str] = []
    section_removals: list[str] = []
    section_downgrades: list[str] = []

    section_headers = {
        "The following packages will be upgraded:": "upgraded",
        "The following packages will be REMOVED:": "removed",
        "The following packages will be DOWNGRADED:": "downgraded",
        "The following packages have unmet dependencies:": "unmet",
        "The following NEW packages will be installed:": "new",
        "The following additional packages will be installed:": "additional",
        "The following packages have been kept back:": "kept_back",
    }

    for raw_line in (stdout or "").splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped in section_headers:
            section = section_headers[stripped]
            continue
        if raw_line[:1].isspace() and section in {"upgraded", "removed", "downgraded", "unmet"}:
            if section == "unmet":
                broken.append(stripped)
            else:
                tokens = [tok.rstrip("*") for tok in stripped.split() if tok.rstrip("*")]
                if section == "upgraded":
                    section_upgrades.extend(tokens)
                elif section == "removed":
                    section_removals.extend(tokens)
                elif section == "downgraded":
                    section_downgrades.extend(tokens)
            continue
        section = None

        skip_match = _APT_SKIP_INSTALLED_RE.match(stripped)
        if skip_match:
            pkg_hit = skip_match.group("skip_pkg") or skip_match.group("newest_pkg")
            if pkg_hit and pkg_hit not in already_installed:
                already_installed.append(pkg_hit)
            continue

        summary_match = _APT_SUMMARY_RE.match(stripped)
        if summary_match:
            summary = {
                "upgraded": int(summary_match.group("upgraded")),
                "newly_installed": int(summary_match.group("newly_installed")),
                "downgraded": int(summary_match.group("downgraded") or "0"),
                "to_remove": int(summary_match.group("to_remove")),
                "not_upgraded": int(summary_match.group("not_upgraded")),
            }
            continue

        if stripped.startswith(("Remv ", "Purg ")):
            remv_match = _APT_REMV_RE.match(stripped)
            if remv_match:
                pkg = remv_match.group("pkg")
                old_ver = remv_match.group("old_ver")
                label = f"{pkg} ({old_ver})" if old_ver else pkg
                if label not in removals:
                    removals.append(label)
            else:
                removals.append(stripped)
            continue

        if stripped.startswith("Inst "):
            inst_match = _APT_INST_RE.match(stripped)
            if not inst_match:
                broken.append(f"malformed Inst line: {stripped}")
                continue
            pkg = inst_match.group("pkg")
            base_pkg = pkg.split(":", 1)[0]
            old_ver = inst_match.group("old_ver")
            new_ver = inst_match.group("new_ver")
            trailing = inst_match.group("trailing")
            if trailing:
                broken.append(f"{pkg} has unresolved dependencies {trailing}")
            if old_ver is not None:
                is_downgrade = (
                    pkg in section_downgrades
                    or base_pkg in section_downgrades
                    or (bool(old_ver) and _compare_deb_versions(old_ver, new_ver) > 0)
                )
                label = f"{pkg} ({old_ver or 'installed'} -> {new_ver})"
                target_list = downgrades if is_downgrade else upgrades
                if label not in target_list:
                    target_list.append(label)
            else:
                snap_ver = snapshot.get(pkg) or snapshot.get(base_pkg)
                if snap_ver is not None:
                    label = f"{pkg} ({snap_ver} -> {new_ver})"
                    target_list = (
                        downgrades if _compare_deb_versions(snap_ver, new_ver) > 0 else upgrades
                    )
                    if label not in target_list:
                        target_list.append(label)
                else:
                    new_installs.append((pkg, new_ver))
            continue

        if stripped.startswith("Conf "):
            conf_match = _APT_CONF_RE.match(stripped)
            if not conf_match or conf_match.group("trailing"):
                broken.append(f"broken Conf line: {stripped}")
                continue
            configured[conf_match.group("pkg")] = conf_match.group("new_ver")
            continue

        if stripped.startswith("E:"):
            broken.append(stripped)

    for raw_err in (stderr or "").splitlines():
        err_stripped = raw_err.strip()
        if err_stripped:
            broken.append(err_stripped)

    def _already_recorded(pkg_name: str, items: list[str]) -> bool:
        base = pkg_name.split(":", 1)[0]
        return any(
            item == pkg_name
            or item == base
            or item.startswith(f"{pkg_name} ")
            or item.startswith(f"{base} ")
            for item in items
        )

    for pkg in section_upgrades:
        if not _already_recorded(pkg, upgrades):
            snap_ver = snapshot.get(pkg) or snapshot.get(pkg.split(":", 1)[0])
            upgrades.append(f"{pkg} ({snap_ver} -> upgraded)" if snap_ver else pkg)
    for pkg in section_downgrades:
        if not _already_recorded(pkg, downgrades):
            snap_ver = snapshot.get(pkg) or snapshot.get(pkg.split(":", 1)[0])
            downgrades.append(f"{pkg} ({snap_ver} -> downgraded)" if snap_ver else pkg)
    for pkg in section_removals:
        if not _already_recorded(pkg, removals):
            snap_ver = snapshot.get(pkg) or snapshot.get(pkg.split(":", 1)[0])
            removals.append(f"{pkg} ({snap_ver})" if snap_ver else pkg)

    req_label = ", ".join(requested_packages) if requested_packages else "requested packages"
    policy_tail = (
        "Kinaiya refuses to upgrade, downgrade, or remove existing system packages, "
        "and never runs `sudo apt-get update` or `sudo apt-get upgrade` for you."
    )

    mutation_reasons: list[str] = []
    if upgrades or (summary is not None and summary["upgraded"] > 0):
        offending = ", ".join(upgrades) if upgrades else f"{summary['upgraded']} package(s)"  # type: ignore[index]
        mutation_reasons.append(f"upgrade existing package(s) [{offending}]")
    if downgrades or (summary is not None and summary["downgraded"] > 0):
        offending = ", ".join(downgrades) if downgrades else f"{summary['downgraded']} package(s)"  # type: ignore[index]
        mutation_reasons.append(f"downgrade existing package(s) [{offending}]")
    if removals or (summary is not None and summary["to_remove"] > 0):
        offending = ", ".join(removals) if removals else f"{summary['to_remove']} package(s)"  # type: ignore[index]
        mutation_reasons.append(f"remove existing package(s) [{offending}]")
    if mutation_reasons:
        raise InstallError(
            f"Out-of-date system blocker: cannot install missing dependencies ({req_label}): "
            f"apt solver transaction would {'; '.join(mutation_reasons)}. "
            f"Please update or reconcile those packages manually first; {policy_tail}"
        )

    if already_installed:
        raise InstallError(
            f"Out-of-date system blocker: cannot install ({req_label}): "
            f"package(s) [{', '.join(already_installed)}] are already installed. {policy_tail}"
        )

    if returncode != 0 or broken:
        detail = broken[-1] if broken else f"apt-get exited {returncode}"
        raise InstallError(
            f"Out-of-date system blocker: could not install missing dependencies ({req_label}) "
            f"with `--no-upgrade` ({detail}). An existing installed package or your local apt package index "
            f"is out of date. Please update that specific package or refresh your package index manually "
            f"first; {policy_tail}"
        )

    if summary is None:
        raise InstallError(
            f"Out-of-date system blocker: apt-get simulation for ({req_label}) did not produce a "
            f"verifiable solver summary. {policy_tail}"
        )

    if summary["newly_installed"] <= 0 or summary["newly_installed"] != len(new_installs):
        raise InstallError(
            f"Out-of-date system blocker: apt-get simulation for ({req_label}) reported "
            f"{summary['newly_installed']} newly installed package(s), but {len(new_installs)} "
            f"verified Inst entry/entries were parsed. {policy_tail}"
        )

    seen_pkgs: set[str] = set()
    by_name: dict[str, str] = {}
    for pkg, ver in new_installs:
        base_pkg = pkg.split(":", 1)[0]
        if pkg in seen_pkgs or base_pkg in seen_pkgs:
            raise InstallError(
                f"Out-of-date system blocker: duplicate Inst entry for {pkg} in apt simulation. {policy_tail}"
            )
        if configured.get(pkg) != ver:
            raise InstallError(
                f"Out-of-date system blocker: missing or mismatched Conf entry for {pkg}={ver} in apt simulation. {policy_tail}"
            )
        seen_pkgs.add(pkg)
        seen_pkgs.add(base_pkg)
        by_name[pkg] = ver
        by_name[base_pkg] = ver

    for req in requested_packages:
        req_name, req_ver = _validate_apt_package_spec(req, allow_version_pin=True)
        req_base = req_name.split(":", 1)[0]
        resolved_ver = by_name.get(req_name) or by_name.get(req_base)
        if resolved_ver is None:
            raise InstallError(
                f"Out-of-date system blocker: requested package {req_name} was not present in "
                f"verified new-install set for ({req_label}). {policy_tail}"
            )
        if req_ver is not None and resolved_ver != req_ver:
            raise InstallError(
                f"Out-of-date system blocker: requested package {req} resolved to {resolved_ver}. {policy_tail}"
            )

    return {
        "requested_packages": list(requested_packages),
        "new_installs": list(new_installs),
        "pinned_packages": [f"{pkg}={ver}" for pkg, ver in new_installs],
        "summary": summary,
    }


def _active_dpkg_snapshot(
    *,
    status_path: Path | None,
    env: dict[str, str] | None,
    runner: Any,
) -> dict[str, str]:
    active_env = os.environ if env is None else env
    has_explicit_status = (
        status_path is not None
        or "APT_CONFIG" in active_env
        or DEFAULT_DPKG_STATUS_PATH != Path("/var/lib/dpkg/status")
    )
    is_real_runner = runner is _REAL_SUBPROCESS_RUN and subprocess.run is _REAL_SUBPROCESS_RUN
    if not has_explicit_status and not is_real_runner:
        return {}
    return installed_packages_snapshot(status_path, env=env)


def verify_apt_no_existing_package_changes(
    packages: list[str] | tuple[str, ...],
    *,
    env: dict[str, str] | None = None,
    runner: Any = None,
    status_path: Path | None = None,
    expected_snapshot: dict[str, str] | None = None,
    expected_pinned: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Simulate `apt-get install` and refuse if any existing package would be upgraded, downgraded, or removed."""
    if not packages:
        raise InstallError("Refusing to verify an empty dependency package list")
    for pkg in packages:
        _validate_apt_package_spec(pkg, allow_version_pin=True)

    active_runner = subprocess.run if runner is None else runner
    policy_tail = (
        "Kinaiya refuses to upgrade, downgrade, or remove existing system packages, "
        "and never runs `sudo apt-get update` or `sudo apt-get upgrade` for you."
    )

    pre_snapshot = _active_dpkg_snapshot(status_path=status_path, env=env, runner=active_runner)
    if expected_snapshot is not None and pre_snapshot != expected_snapshot:
        raise InstallError(
            "Out-of-date system blocker: system package state changed between preflight inspection "
            f"and dependency installation. {policy_tail}"
        )

    already_present: list[str] = []
    for spec in packages:
        pkg_name, _ = _validate_apt_package_spec(spec, allow_version_pin=True)
        base_name = pkg_name.split(":", 1)[0]
        existing_ver = pre_snapshot.get(pkg_name) or pre_snapshot.get(base_name)
        if existing_ver is not None:
            already_present.append(f"{pkg_name} ({existing_ver})")
    if already_present:
        raise InstallError(
            f"Out-of-date system blocker: refusing to install ({', '.join(packages)}) because "
            f"requested package(s) [{', '.join(already_present)}] are already installed. {policy_tail}"
        )

    sim_cmd = apt_simulation_command(packages)
    sim_env = {
        **(os.environ if env is None else env),
        "DEBIAN_FRONTEND": "noninteractive",
        "LC_ALL": "C",
        "LANG": "C",
    }
    try:
        sim_result = active_runner(
            sim_cmd, capture_output=True, text=True, timeout=120, env=sim_env
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallError(
            f"Failed to simulate dependency installation ({', '.join(packages)}) via `{' '.join(sim_cmd)}`: {exc}"
        ) from None

    parsed = parse_apt_simulation_output(
        getattr(sim_result, "stdout", "") or "",
        getattr(sim_result, "stderr", "") or "",
        returncode=getattr(sim_result, "returncode", 1),
        requested_packages=packages,
        installed_snapshot=pre_snapshot,
    )

    post_snapshot = _active_dpkg_snapshot(status_path=status_path, env=env, runner=active_runner)
    if post_snapshot != pre_snapshot:
        raise InstallError(
            "Out-of-date system blocker: system package state changed during apt-get solver verification. "
            f"{policy_tail}"
        )
    for pkg, _ver in parsed["new_installs"]:
        base_pkg = pkg.split(":", 1)[0]
        if pkg in post_snapshot or base_pkg in post_snapshot:
            existing_ver = post_snapshot.get(pkg) or post_snapshot.get(base_pkg)
            raise InstallError(
                f"Out-of-date system blocker: package {pkg} ({existing_ver}) is already installed "
                f"in dpkg status. {policy_tail}"
            )
    if expected_pinned is not None and parsed["pinned_packages"] != list(expected_pinned):
        raise InstallError(
            "Out-of-date system blocker: apt-get solver transaction changed between preflight inspection "
            f"and execution ({parsed['pinned_packages']} != {list(expected_pinned)}). {policy_tail}"
        )

    return {
        **parsed,
        "installed_snapshot": pre_snapshot,
        "simulation_command": sim_cmd,
        "install_command": dependency_install_command(parsed["pinned_packages"]),
    }


def install_missing_dependencies(
    missing: list[str] | tuple[str, ...],
    *,
    env: dict[str, str] | None = None,
    runner: Any = None,
    status_path: Path | None = None,
    expected_snapshot: dict[str, str] | None = None,
    expected_pinned: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Install missing system packages only after verifying zero changes to existing packages."""
    from services.distribution.stage_progress import current_reporter, redact_install_log

    if not missing:
        return []
    for pkg in missing:
        if not isinstance(pkg, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.+-]*", pkg):
            raise InstallError(f"Refusing invalid system dependency name: {pkg!r}")
    reporter = current_reporter()
    active_runner = subprocess.run if runner is None else runner
    verified = verify_apt_no_existing_package_changes(
        missing,
        env=env,
        runner=active_runner,
        status_path=status_path,
        expected_snapshot=expected_snapshot,
        expected_pinned=expected_pinned,
    )
    current_snapshot = _active_dpkg_snapshot(status_path=status_path, env=env, runner=active_runner)
    if current_snapshot != verified["installed_snapshot"]:
        raise InstallError(
            "Out-of-date system blocker: system package state changed before executing apt-get install. "
            "Kinaiya refuses to upgrade, downgrade, or remove existing system packages, "
            "and never runs `sudo apt-get update` or `sudo apt-get upgrade` for you."
        )
    cmd = verified["install_command"]
    exec_env = {
        **(os.environ if env is None else env),
        "DEBIAN_FRONTEND": "noninteractive",
        "LC_ALL": "C",
        "LANG": "C",
    }
    try:
        result = active_runner(cmd, capture_output=True, text=True, timeout=300, env=exec_env)
    except (OSError, subprocess.SubprocessError) as exc:
        if reporter is not None:
            reporter.log_subprocess("dependencies", cmd, 1, None, str(exc))
        raise InstallError(
            f"Failed to install missing dependencies ({', '.join(missing)}) via `{' '.join(cmd)}`: {redact_install_log(str(exc))}"
        ) from None
    if reporter is not None:
        reporter.log_subprocess(
            "dependencies",
            cmd,
            result.returncode,
            getattr(result, "stdout", None),
            getattr(result, "stderr", None),
        )
    if result.returncode != 0:
        detail = redact_install_log(
            (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
        )
        suffix = f" ({detail.splitlines()[-1]})" if detail else ""
        raise InstallError(
            f"Out-of-date system blocker: could not install missing dependencies ({', '.join(missing)}) "
            f"with pinned `--no-upgrade --no-remove`{suffix}. An existing installed package or your local apt "
            "package index is out of date. Please update that specific package or refresh your package index "
            "manually first; Kinaiya refuses to upgrade, downgrade, or remove existing system packages, and "
            "never runs `sudo apt-get update` or `sudo apt-get upgrade` for you."
        )
    return list(missing)


def check_outdated_system_blockers(*, probe_subprocesses: bool = False) -> None:
    """Warn the user if an existing host component is out of date and blocks installation."""
    import ctypes.util
    import platform

    py_major, py_minor = sys.version_info[:2]
    if (py_major, py_minor) < (3, 11):
        raise InstallError(
            f"Out-of-date system blocker: Python {py_major}.{py_minor} is out of date "
            "(Kinaiya requires Python 3.11-3.14). Please update Python first; "
            "the installer will not update existing system packages for you."
        )
    if platform.system() == "Windows":
        win_ver = sys.getwindowsversion()
        if win_ver.build < WINDOWS_BUILD_MIN:
            raise InstallError(
                f"Out-of-date system blocker: Windows build {win_ver.build} is out of date "
                "(Kinaiya requires Windows 11 build >= 22000). Please update Windows first; "
                "the installer will not update existing system packages for you."
            )
        return
    if platform.system() != "Linux":
        return
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        release = {}
    distro_id = release.get("ID")
    version_id = release.get("VERSION_ID", "")
    if distro_id == "ubuntu" and version_id not in {"22.04", "24.04", "26.04"}:
        parsed_ubuntu = _parse_version_tuple(version_id)
        if parsed_ubuntu is not None and parsed_ubuntu < (22, 4):
            raise InstallError(
                f"Out-of-date system blocker: Ubuntu {version_id} is out of date "
                "(Kinaiya requires Ubuntu 22.04, 24.04, or 26.04). Please update Ubuntu first; "
                "the installer will not update your system for you."
            )
    bwrap_bin = shutil.which("bwrap")
    if bwrap_bin is not None:
        bwrap_ver = installed_package_version("bubblewrap")
        if bwrap_ver is None and probe_subprocesses:
            try:
                ver_probe = subprocess.run(
                    [bwrap_bin, "--version"], capture_output=True, text=True, timeout=5
                )
                bwrap_ver = getattr(ver_probe, "stdout", None)
            except (OSError, subprocess.SubprocessError):
                bwrap_ver = None
        parsed_bwrap = _parse_version_tuple(bwrap_ver)
        if parsed_bwrap is not None and parsed_bwrap < MIN_BUBBLEWRAP_VERSION:
            raise InstallError(
                f"Out-of-date system blocker: bubblewrap {bwrap_ver.strip()} is out of date "
                "(Kinaiya requires bubblewrap >= 0.6.1). Please update bubblewrap first; "
                "the installer will not update existing system packages for you."
            )
    if ctypes.util.find_library("seccomp") is not None:
        seccomp_ver = installed_package_version("libseccomp2")
        parsed_seccomp = _parse_version_tuple(seccomp_ver)
        if parsed_seccomp is not None and parsed_seccomp < MIN_LIBSECCOMP_VERSION:
            raise InstallError(
                f"Out-of-date system blocker: libseccomp2 {seccomp_ver.strip()} is out of date "
                "(Kinaiya requires libseccomp2 >= 2.5). Please update libseccomp2 first; "
                "the installer will not update existing system packages for you."
            )


def preflight(layout, *, allow_missing_dependencies: bool = False):
    import platform

    layout.validate()
    system = platform.system()
    if system == "Windows":
        if _is_windows_admin():
            raise InstallError(
                "Do not run the installer as Administrator; run as a standard unprivileged user"
            )
        check_outdated_system_blockers(probe_subprocesses=True)
        if platform.machine().lower() not in {"amd64", "x86_64"} or not (
            3,
            11,
        ) <= sys.version_info[:2] <= (3, 14):
            raise InstallError("Require x86_64/AMD64 and Python 3.11-3.14 with venv/ensurepip")
        if _is_windowsapps_python(sys.executable):
            raise InstallError(
                "WindowsApps Python alias stub is unsupported; install official Python 3.11-3.14 x64"
            )
        if not _venv_available():
            raise InstallError(
                f"Python {sys.version_info[0]}.{sys.version_info[1]} lacks venv/ensurepip"
            )
        ancestor = next(p for p in [layout.install, *layout.install.parents] if p.exists())
        if shutil.disk_usage(ancestor).free < 1024**3:
            raise InstallError(
                "Insufficient disk: at least 1 GiB free is required for Agent-only staging"
            )
        try:
            probe = subprocess.run(
                [sys.executable, "-m", "core.platform.win32_sandbox", "--preflight-probe"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if probe.returncode:
                raise InstallError(
                    "Win32 AppContainer/LPAC sandbox probe denied; never disable isolation"
                )
        except (OSError, subprocess.SubprocessError):
            raise InstallError(
                "Win32 AppContainer/LPAC sandbox probe failed; verify Windows 11 AppContainer support"
            ) from None
        return {
            "platform": "windows",
            "architecture": platform.machine(),
            "windows_build": int(sys.getwindowsversion().build),
            "python": platform.python_version(),
            "sandbox_probe": "passed",
        }
    if system != "Linux":
        raise InstallError("Native Linux or Windows 11 required; macOS/WSL are not qualified")
    if os.geteuid() == 0:
        raise InstallError(
            "Do not run the installer as root; the CLI invokes sudo only for missing dependencies"
        )
    check_outdated_system_blockers(probe_subprocesses=True)
    release = platform.freedesktop_os_release()
    if release.get("ID") != "ubuntu" or release.get("VERSION_ID") not in {
        "22.04",
        "24.04",
        "26.04",
    }:
        raise InstallError(
            "Initial candidate baseline is Ubuntu 22.04/24.04/26.04 only; see docs/linux-installation.md"
        )
    if platform.machine() not in {"x86_64", "aarch64"} or not (3, 11) <= sys.version_info[:2] <= (
        3,
        14,
    ):
        raise InstallError("Require x86_64/aarch64 and Python 3.11-3.14 with venv/ensurepip")
    missing = missing_system_dependencies()
    if missing and not allow_missing_dependencies:
        sim = " ".join(apt_simulation_command(missing))
        cmd = " ".join(dependency_install_command(missing))
        raise InstallError(
            f"Missing required system dependencies: {', '.join(missing)}. "
            f"Run `kinaiya install` or verify with `{sim}` before `{cmd}` "
            "(pins exact package=version; refuses any upgrade, downgrade, or removal; never runs apt-get update/upgrade)"
        )
    ancestor = next(p for p in [layout.install, *layout.install.parents] if p.exists())
    if shutil.disk_usage(ancestor).free < 1024**3:
        raise InstallError(
            "Insufficient disk: at least 1 GiB free is required for Agent-only staging"
        )
    binary = shutil.which("bwrap")
    if binary is not None:
        try:
            probe = subprocess.run(
                [
                    binary,
                    "--unshare-all",
                    "--die-with-parent",
                    "--new-session",
                    "--ro-bind",
                    "/",
                    "/",
                    "--proc",
                    "/proc",
                    "--dev",
                    "/dev",
                    "--tmpfs",
                    "/tmp",
                    "--clearenv",
                    "/usr/bin/true",
                ],
                capture_output=True,
                timeout=15,
            )
            if probe.returncode:
                raise InstallError(
                    "bubblewrap namespace probe denied; configure host isolation, never disable it"
                )
        except (OSError, subprocess.SubprocessError):
            raise InstallError(
                "bubblewrap namespace probe failed; verify kernel/user namespace policy"
            ) from None
    result: dict[str, Any] = {
        "platform": "linux",
        "architecture": platform.machine(),
        "distro": release.get("VERSION_ID"),
        "python": platform.python_version(),
        "sandbox_probe": "passed" if binary is not None else "pending_dependencies",
    }
    if missing:
        result["missing_dependencies"] = missing
    return result


SUPPORTED_ROLE_ADAPTERS: dict[str, tuple[str, ...]] = {
    "agent": ("lmstudio", "meta"),
    "converse": ("lmstudio", "compatible", "meta"),
    "decisions": ("compatible", "laya", "native_d1", "meta"),
}


def _build_role_profile(
    role: str,
    *,
    endpoint: Any,
    model: Any,
    kind: Any = None,
    allow_cloud: Any = False,
    credential_env: Any = None,
    context_tokens: Any = None,
    max_tokens: Any = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from services.launcher import validate_setup_provider

    if role not in SUPPORTED_ROLE_ADAPTERS:
        raise InstallError(f"Unsupported provider role {role!r}")
    if extra and "api_key" in extra:
        raise InstallError("Credentials accept an environment variable NAME only, never an API key")
    if not isinstance(endpoint, str) or not endpoint or any(c.isspace() for c in endpoint):
        raise InstallError(
            "Use a credential-free loopback endpoint, or HTTPS with explicit cloud disclosure"
        )
    if type(allow_cloud) is not bool:
        raise InstallError("Cloud disclosure must be an explicit boolean")
    url = urlsplit(endpoint)
    local = url.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        url.scheme not in {"http", "https", "ws", "wss"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or (not local and (not allow_cloud or url.scheme not in {"https", "wss"}))
    ):
        raise InstallError(
            "Use a credential-free loopback endpoint, or HTTPS with explicit cloud disclosure"
        )
    if not isinstance(model, str) or not 1 <= len(model) <= 200 or any(ord(c) < 32 for c in model):
        raise InstallError("Select an explicit bounded model name")
    if credential_env is not None and (
        not isinstance(credential_env, str)
        or not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,127}", credential_env)
    ):
        raise InstallError("Credentials accept an environment variable NAME only, never an API key")

    # Never infer provider kind from the model name; adapter selection is explicit
    # or derived strictly from the role and local/cloud endpoint mode.
    if kind is None:
        selected_kind = ("meta" if allow_cloud else "lmstudio") if role == "agent" else "compatible"
    else:
        if not isinstance(kind, str):
            raise InstallError(f"Adapter kind for {role} must be a string")
        selected_kind = kind

    if selected_kind not in SUPPORTED_ROLE_ADAPTERS[role]:
        if role == "agent" and selected_kind == "compatible":
            raise InstallError(
                "Adapter 'compatible' does not implement exact complete-request measurement "
                "(prepare_complete) required by Agent; select 'lmstudio' for local native "
                "loopback or 'meta' with explicit cloud disclosure"
            )
        raise InstallError(
            f"Unsupported {role} adapter kind {selected_kind!r}; supported {role} adapters: "
            f"{', '.join(SUPPORTED_ROLE_ADAPTERS[role])}"
        )

    if selected_kind != "lmstudio" and url.scheme not in {"http", "https"}:
        raise InstallError(
            "Use a credential-free loopback endpoint, or HTTPS with explicit cloud disclosure"
        )

    if selected_kind == "lmstudio":
        if allow_cloud or not local:
            raise InstallError(
                "Native LM Studio adapter supports local loopback only (allow_cloud=False); "
                "select 'meta' for cloud endpoints"
            )
        if credential_env is not None:
            raise InstallError(
                "Native LM Studio loopback adapter does not use API key credentials; "
                "omit credential_env or select 'meta' with allow_cloud"
            )
        profile: dict[str, Any] = {
            "kind": "lmstudio",
            "base_url": endpoint,
            "model": model,
            "allow_cloud": False,
            "max_tokens": 128 if max_tokens is None else max_tokens,
            "reasoning_effort": "none",
        }
    elif selected_kind == "meta":
        if not allow_cloud:
            raise InstallError(
                "Adapter 'meta' requires explicit cloud disclosure (allow_cloud=True)"
            )
        secret_ref = extra.get("secret_ref") if extra else None
        if not credential_env and secret_ref != "muse":
            raise InstallError(
                "Adapter 'meta' requires an explicit credential_env environment variable name"
            )
        profile = {
            "kind": "meta",
            "base_url": endpoint,
            "model": model,
            "allow_cloud": True,
            "max_tokens": 2048 if max_tokens is None else max_tokens,
            "context_tokens": 32768 if context_tokens is None else context_tokens,
        }
        if role == "agent":
            profile["structured_actions"] = True
            profile["action_format"] = extra.get("action_format", "flat-v1") if extra else "flat-v1"
        if credential_env:
            profile["api_key_env"] = credential_env
        if secret_ref is not None:
            profile["secret_ref"] = secret_ref
        if extra and extra.get("reasoning_effort"):
            profile["reasoning_effort"] = extra["reasoning_effort"]
    elif selected_kind in {"laya", "native_d1"}:
        if allow_cloud or not local:
            raise InstallError(
                f"Adapter {selected_kind!r} supports local loopback Decisions endpoints only"
            )
        profile = {
            "kind": selected_kind,
            "base_url": endpoint,
            "model": model,
        }
        if credential_env:
            profile["api_key_env"] = credential_env
        if selected_kind == "native_d1":
            profile["min_confidence"] = (
                extra.get("min_confidence", 0.6)
                if extra and extra.get("min_confidence") is not None
                else 0.6
            )
        if extra and "expected_artifact_sha256" in extra:
            profile["expected_artifact_sha256"] = extra["expected_artifact_sha256"]
    else:
        profile = {
            "kind": selected_kind,
            "base_url": endpoint,
            "model": model,
            "allow_cloud": allow_cloud,
            "max_tokens": 2048 if max_tokens is None else max_tokens,
        }
        if credential_env:
            profile["api_key_env"] = credential_env
        if extra and "reasoning_effort" in extra:
            profile["reasoning_effort"] = extra["reasoning_effort"]

    try:
        validate_setup_provider(role, profile)
    except (ValueError, RuntimeError, TypeError, KeyError) as exc:
        raise InstallError(str(exc)) from None
    return profile


def _build_role_from_mapping(role: str, spec: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(spec, dict):
        raise InstallError(f"Role configuration for {role} must be a mapping")
    spec_kind = spec.get("adapter") if "adapter" in spec else spec.get("kind")
    if "adapter" in spec and "kind" in spec and spec["adapter"] != spec["kind"]:
        raise InstallError(f"Conflicting adapter/kind in {role} role configuration")
    spec_endpoint = spec.get("endpoint") if "endpoint" in spec else spec.get("base_url")
    spec_cred = spec.get("credential_env") if "credential_env" in spec else spec.get("api_key_env")
    return _build_role_profile(
        role,
        endpoint=spec_endpoint,
        model=spec.get("model"),
        kind=spec_kind,
        allow_cloud=spec.get("allow_cloud", False),
        credential_env=spec_cred,
        context_tokens=spec.get("context_tokens"),
        max_tokens=spec.get("max_tokens"),
        extra=spec,
    )


def reconfigure_section(
    layout,
    section: str,
    *,
    endpoint=None,
    model=None,
    kind=None,
    adapter=None,
    allow_cloud=False,
    credential_env=None,
    converse=False,
    agent=True,
    decisions=None,
    context_tokens=None,
    reasoning_effort=None,
    converse_profile=None,
    decisions_profile=None,
):
    """Atomically reconfigure one setup section while preserving all unrelated settings."""
    import copy

    from services.common.auth import load_or_create_tokens
    from services.distribution.wizard_navigation import validate_setup_section
    from services.launcher import initialize

    check_outdated_system_blockers(probe_subprocesses=False)
    target_section = validate_setup_section(section)
    layout.validate()
    if (layout.install / "layout.json").exists() and target_section != "workspace":
        verify_layout(layout)
    if kind is not None and adapter is not None and kind != adapter:
        raise InstallError("Conflicting Agent adapter kind arguments")
    selected_kind = adapter if adapter is not None else kind

    from services.common.topology import SubsystemTopology

    if target_section == "services":
        try:
            topology = SubsystemTopology(agent, converse, decisions)
        except ValueError as exc:
            raise InstallError(str(exc)) from None
        if not layout.config.exists():
            raise InstallError("Existing configuration required; run full setup first")
        from services.settings.subsystems import (
            CoreSubsystemConflict,
            CoreSubsystemUnavailable,
            CoreSubsystemUnavailableWithRequest,
            save_local_mode,
        )

        try:
            return save_local_mode(layout.config, layout.data, layout.workspace, topology.mode)
        except CoreSubsystemUnavailableWithRequest as exc:
            raise InstallError(
                "Core subsystem save is unconfirmed; reconcile with "
                f"kinaiya setup services --lookup-service-change {exc.key}"
            ) from None
        except CoreSubsystemConflict:
            raise InstallError(
                "Core subsystem authority changed; inspect the original selection"
            ) from None
        except (CoreSubsystemUnavailable, OSError, ValueError):
            raise InstallError("Core subsystem selection authority is unavailable") from None

    if not os.path.lexists(layout.config):
        if target_section == "model":
            res = setup(
                layout,
                endpoint=endpoint,
                model=model,
                kind=kind,
                adapter=adapter,
                allow_cloud=allow_cloud,
                credential_env=credential_env,
                converse=False,
                context_tokens=context_tokens,
            )
            res["section"] = target_section
            return res
        for directory in (layout.config.parent, layout.data):
            ensure_owner_dir(directory, inherit_children=IS_WINDOWS)
        layout.workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        with redirect_stdout(io.StringIO()):
            initialize(SimpleNamespace(data_dir=layout.data, config=layout.config))
        init_cfg = json.loads(layout.config.read_text(encoding="utf-8"))
        init_cfg.pop("voice", None)
        init_cfg.setdefault("distribution", {"converse": False})
        atomic_json(layout.config, init_cfg)

    original_config_bytes = layout.config.read_bytes()
    existing_config = read_json(layout.config)
    if not isinstance(existing_config, dict):
        raise InstallError("Malformed configuration; preserve files for recovery")
    config = copy.deepcopy(existing_config)

    backup = layout.config.with_name(layout.config.name + ".bak." + uuid.uuid4().hex)
    bfd = open_nofollow(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        harden_owner_only(bfd)
        with os.fdopen(bfd, "wb") as bstream:
            bfd = -1
            bstream.write(original_config_bytes)
            bstream.flush()
            os.fsync(bstream.fileno())
    finally:
        if bfd != -1:
            os.close(bfd)

    layout_marker = layout.install / "layout.json"
    layout_backup: Path | None = None
    if target_section == "workspace" and layout_marker.exists():
        original_layout_bytes = layout_marker.read_bytes()
        layout_backup = layout_marker.with_name(layout_marker.name + ".bak." + uuid.uuid4().hex)
        lfd = open_nofollow(layout_backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            harden_owner_only(lfd)
            with os.fdopen(lfd, "wb") as lstream:
                lfd = -1
                lstream.write(original_layout_bytes)
                lstream.flush()
                os.fsync(lstream.fileno())
        finally:
            if lfd != -1:
                os.close(lfd)

    try:
        if target_section == "workspace":
            for directory in (layout.config.parent, layout.data):
                ensure_owner_dir(directory, inherit_children=IS_WINDOWS)
            layout.workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not (layout.data / "service-tokens.json").exists():
                load_or_create_tokens(layout.data)
            dist = config.get("distribution")
            dist_map = dict(dist) if isinstance(dist, dict) else {"converse": False}
            dist_map["workspace"] = str(layout.workspace)
            dist_map["data_dir"] = str(layout.data)
            config["distribution"] = dist_map
        elif target_section == "model":
            agent_built = _build_role_profile(
                "agent",
                endpoint=endpoint,
                model=model,
                kind=selected_kind,
                allow_cloud=allow_cloud,
                credential_env=credential_env,
                context_tokens=context_tokens,
                extra={"reasoning_effort": reasoning_effort} if reasoning_effort else None,
            )
            providers = config.get("providers")
            providers_map = dict(providers) if isinstance(providers, dict) else {}
            providers_map["agent"] = dict(agent_built)
            config["providers"] = providers_map
        elif target_section == "converse":
            providers = config.get("providers")
            providers_map = dict(providers) if isinstance(providers, dict) else {}
            agent_cfg = (
                providers_map.get("agent") if isinstance(providers_map.get("agent"), dict) else {}
            )
            enable_converse = bool(converse or converse_profile is not None)
            if enable_converse:
                if converse_profile is not None:
                    converse_built = _build_role_from_mapping("converse", converse_profile)
                else:
                    fallback_ep = endpoint or agent_cfg.get("base_url", "http://127.0.0.1:1234")
                    fallback_model = model or agent_cfg.get("model", "")
                    fallback_cloud = bool(agent_cfg.get("allow_cloud", allow_cloud))
                    fallback_cred = credential_env or agent_cfg.get("api_key_env")
                    converse_default_kind = (
                        "lmstudio" if agent_cfg.get("kind") == "lmstudio" else "compatible"
                    )
                    converse_built = _build_role_profile(
                        "converse",
                        endpoint=fallback_ep,
                        model=fallback_model,
                        kind=converse_default_kind,
                        allow_cloud=fallback_cloud,
                        credential_env=fallback_cred,
                    )
                if decisions_profile is not None:
                    decisions_built = _build_role_from_mapping("decisions", decisions_profile)
                else:
                    decisions_built = _build_role_profile(
                        "decisions",
                        endpoint=converse_built["base_url"],
                        model=converse_built["model"],
                        kind="compatible",
                        allow_cloud=converse_built.get("allow_cloud", False),
                        credential_env=converse_built.get("api_key_env"),
                    )
                providers_map["converse"] = dict(converse_built)
                providers_map["decisions"] = dict(decisions_built)
                config["providers"] = providers_map
            elif decisions_profile is not None:
                providers_map["decisions"] = _build_role_from_mapping(
                    "decisions", decisions_profile
                )
                config["providers"] = providers_map
            dist = config.get("distribution")
            dist_map = dict(dist) if isinstance(dist, dict) else {}
            dist_map["converse"] = enable_converse
            if enable_converse:
                dist_map["decisions"] = True
            if decisions is not None:
                try:
                    topology = SubsystemTopology(agent, enable_converse, decisions)
                except ValueError as exc:
                    raise InstallError(str(exc)) from None
                dist_map.update(agent=topology.agent, decisions=topology.decisions)
            elif not agent:
                dist_map["agent"] = False
            config["distribution"] = dist_map

        if target_section == "converse":
            _preserve_core_selection(layout, SubsystemTopology.from_config(config))
        atomic_json(layout.config, config)
        if target_section == "workspace" and layout_marker.exists():
            atomic_json(
                layout_marker,
                {key: str(value) for key, value in asdict(layout).items()},
            )
    except BaseException:
        if backup.exists():
            os.replace(backup, layout.config)
        if layout_backup is not None and layout_backup.exists():
            os.replace(layout_backup, layout_marker)
        raise
    finally:
        backup.unlink(missing_ok=True)
        if layout_backup is not None:
            layout_backup.unlink(missing_ok=True)

    result = {
        "ready": False,
        "provider_connection": "not_checked",
        "section": target_section,
        "next": "kinaiya serve host",
    }
    return result


def _preserve_core_selection(layout, topology):
    from services.settings.subsystems import CoreSubsystemUnavailable, read_selection

    try:
        selection = read_selection(layout.data, layout.workspace)
    except (CoreSubsystemUnavailable, ValueError, OSError):
        raise InstallError("Core subsystem selection is invalid or unavailable") from None
    if selection is not None and selection.source == "saved" and selection.mode != topology.mode:
        raise InstallError(
            "Core subsystem selection differs; change it explicitly in Core Options or setup services first"
        )


def setup(
    layout,
    *,
    endpoint=None,
    model=None,
    kind=None,
    adapter=None,
    allow_cloud=False,
    credential_env=None,
    converse=False,
    agent=True,
    decisions=None,
    context_tokens=None,
    reasoning_effort=None,
    roles=None,
    converse_profile=None,
    decisions_profile=None,
    section: str | None = None,
    allow_existing=False,
):
    """Reuse native init; configuration is not evidence of provider/task readiness."""
    if section is not None:
        return reconfigure_section(
            layout,
            section,
            endpoint=endpoint,
            model=model,
            kind=kind,
            adapter=adapter,
            allow_cloud=allow_cloud,
            credential_env=credential_env,
            converse=converse,
            agent=agent,
            decisions=decisions,
            context_tokens=context_tokens,
            reasoning_effort=reasoning_effort,
            converse_profile=converse_profile,
            decisions_profile=decisions_profile,
        )
    from services.launcher import initialize

    check_outdated_system_blockers(probe_subprocesses=False)
    layout.validate()
    if (layout.install / "layout.json").exists():
        verify_layout(layout)
    had_existing_config = os.path.lexists(layout.config)
    if had_existing_config and not allow_existing:
        raise InstallError("Preserving existing configuration; edit it explicitly instead")
    if kind is not None and adapter is not None and kind != adapter:
        raise InstallError("Conflicting Agent adapter kind arguments")
    selected_kind = adapter if adapter is not None else kind

    if roles is not None:
        if not isinstance(roles, dict) or not set(roles).issubset(SUPPORTED_ROLE_ADAPTERS):
            raise InstallError("Roles must map only 'agent', 'converse', and 'decisions'")
    role_map = dict(roles) if roles else {}
    if converse_profile is not None:
        if "converse" in role_map:
            raise InstallError("Conflicting converse role configuration")
        role_map["converse"] = converse_profile
    if decisions_profile is not None:
        if "decisions" in role_map:
            raise InstallError("Conflicting decisions role configuration")
        role_map["decisions"] = decisions_profile

    from services.common.topology import SubsystemTopology

    try:
        if type(converse) is not bool:
            raise ValueError("Subsystem selections must be booleans")
        topology = SubsystemTopology(
            agent,
            (converse or "converse" in role_map) if decisions is None else converse,
            (converse or "converse" in role_map or "decisions" in role_map)
            if decisions is None
            else decisions,
        )
    except ValueError as exc:
        raise InstallError(str(exc)) from None

    _preserve_core_selection(layout, topology)

    if "agent" in role_map:
        agent_built = _build_role_from_mapping("agent", role_map["agent"])
    elif agent:
        agent_built = _build_role_profile(
            "agent",
            endpoint=endpoint,
            model=model,
            kind=selected_kind,
            allow_cloud=allow_cloud,
            credential_env=credential_env,
            context_tokens=context_tokens,
            extra={"reasoning_effort": reasoning_effort} if reasoning_effort else None,
        )
    else:
        agent_built = None

    converse_built = (
        _build_role_from_mapping("converse", role_map["converse"])
        if "converse" in role_map
        else None
    )
    decisions_built = (
        _build_role_from_mapping("decisions", role_map["decisions"])
        if "decisions" in role_map
        else None
    )

    if converse_built is not None:
        effective_converse = converse_built
    elif converse:
        base_ep = agent_built["base_url"] if agent_built else (endpoint or "http://127.0.0.1:1234")
        base_model = (
            agent_built["model"] if agent_built else (model or "meta-llama/llama-3.2-3b-instruct")
        )
        base_kind = (
            ("lmstudio" if agent_built["kind"] == "lmstudio" else "compatible")
            if agent_built
            else (selected_kind or "compatible")
        )
        base_cloud = agent_built["allow_cloud"] if agent_built else allow_cloud
        base_cred = agent_built.get("api_key_env") if agent_built else credential_env
        effective_converse = _build_role_profile(
            "converse",
            endpoint=base_ep,
            model=base_model,
            kind=base_kind,
            allow_cloud=base_cloud,
            credential_env=base_cred,
        )
    else:
        effective_converse = None
    if decisions_built is not None:
        effective_decisions = decisions_built
    elif converse:
        base_ep = agent_built["base_url"] if agent_built else (endpoint or "http://127.0.0.1:1234")
        base_model = (
            agent_built["model"] if agent_built else (model or "meta-llama/llama-3.2-3b-instruct")
        )
        base_cloud = agent_built["allow_cloud"] if agent_built else allow_cloud
        base_cred = agent_built.get("api_key_env") if agent_built else credential_env
        effective_decisions = _build_role_profile(
            "decisions",
            endpoint=base_ep,
            model=base_model,
            kind="compatible",
            allow_cloud=base_cloud,
            credential_env=base_cred,
        )
    else:
        effective_decisions = None

    for directory in (layout.config.parent, layout.data):
        ensure_owner_dir(directory, inherit_children=IS_WINDOWS)
    layout.workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
    with redirect_stdout(io.StringIO()):
        initialize(SimpleNamespace(data_dir=layout.data, config=layout.config))
    config = json.loads(layout.config.read_text())
    config.pop("voice", None)
    config.setdefault("providers", {})

    if agent_built is not None:
        config["providers"]["agent"] = dict(agent_built)
    elif not had_existing_config:
        config["providers"].pop("agent", None)
    if effective_converse is not None:
        config["providers"]["converse"] = dict(effective_converse)
    if effective_decisions is not None:
        config["providers"]["decisions"] = dict(effective_decisions)

    existing_distribution = config.get("distribution", {})
    if not isinstance(existing_distribution, dict):
        raise InstallError("Subsystem distribution selection must be an object")
    dist_map: dict[str, Any] = {**existing_distribution, "converse": topology.converse}
    # Retain the historical first Agent-only shape; documented missing-field
    # defaults express the same validated graph. Existing explicit selectors
    # are always updated, including turning a formerly enabled role off.
    if topology.decisions or "decisions" in dist_map:
        dist_map["decisions"] = topology.decisions
    if not topology.agent or "agent" in dist_map:
        dist_map["agent"] = topology.agent
    config["distribution"] = dist_map
    atomic_json(layout.config, config)
    return {"ready": False, "provider_connection": "not_checked", "next": "kinaiya serve host"}


class InstallError(RuntimeError):
    """Actionable refusal; never includes downloaded bodies or secret configuration."""


def _windows_local_app_data(home: Path) -> Path:
    env_local = os.environ.get("LOCALAPPDATA", "").strip()
    env_user = os.environ.get("USERPROFILE", "").strip()
    abs_home = os.path.normcase(os.path.abspath(home))
    if env_local:
        abs_local = os.path.abspath(env_local)
        if (env_user and abs_home == os.path.normcase(os.path.abspath(env_user))) or Path(
            abs_local
        ).is_relative_to(Path(os.path.abspath(home))):
            return Path(abs_local)
    return home / "AppData" / "Local"


def _same_path(left: Path | str, right: Path | str) -> bool:
    a = os.path.abspath(left)
    b = os.path.abspath(right)
    return os.path.normcase(a) == os.path.normcase(b) if IS_WINDOWS else a == b


@dataclass(frozen=True)
class Layout:
    install: Path
    data: Path
    config: Path
    workspace: Path
    cache: Path
    bin: Path

    @classmethod
    def for_home(cls, home: Path, *, install_root: Path | None = None):
        if IS_WINDOWS:
            base = _windows_local_app_data(home) / "Kinaiya"
            return cls(
                install_root if install_root is not None else base / "install",
                base / "data",
                base / "config" / "config.json",
                home / "Kinaiya Workspace",
                base / "cache",
                base / "bin",
            )
        return cls(
            install_root if install_root is not None else home / ".local/share/kinaiya/install",
            home / ".local/share/kinaiya/data",
            home / ".config/kinaiya/config.json",
            home / "Kinaiya Workspace",
            home / ".cache/kinaiya",
            home / ".local/bin",
        )

    def validate(self):
        roots = [self.install, self.data, self.config.parent, self.workspace, self.cache, self.bin]
        for path in [*roots, self.config]:
            if not path.is_absolute() or any(ord(c) < 32 for c in str(path)):
                raise InstallError("Locations must be absolute paths without control characters")
            if is_reparse_point(path) or not _same_path(path.resolve(), os.path.abspath(path)):
                raise InstallError("Locations cannot use symlink aliases")
        for i, path in enumerate(roots):
            for other in roots[i + 1 :]:
                if IS_WINDOWS:
                    p_norm = Path(os.path.normcase(os.path.abspath(path)))
                    o_norm = Path(os.path.normcase(os.path.abspath(other)))
                    if p_norm == o_norm or p_norm in o_norm.parents or o_norm in p_norm.parents:
                        raise InstallError(
                            "Install, data, config, workspace and cache must be disjoint"
                        )
                elif path == other or path in other.parents or other in path.parents:
                    raise InstallError(
                        "Install, data, config, workspace and cache must be disjoint"
                    )


def _build_windows_protected_paths() -> tuple[frozenset[str], tuple[str, ...]]:
    roots: set[str] = {f"{letter}:\\" for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
    trees: set[str] = set()
    for env_name, default_val in (
        ("SystemRoot", r"C:\Windows"),
        ("ProgramFiles", r"C:\Program Files"),
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        ("ProgramData", r"C:\ProgramData"),
    ):
        raw = os.environ.get(env_name) or default_val
        if raw:
            norm = os.path.abspath(raw)
            roots.add(norm)
            trees.add(norm)
    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        norm_up = os.path.abspath(user_profile)
        roots.add(norm_up)
        up_parent = os.path.dirname(norm_up)
        if up_parent and up_parent != norm_up:
            roots.add(up_parent)
    return frozenset(roots), tuple(sorted(trees))


_LINUX_PROTECTED_INSTALL_ROOTS: frozenset[str] = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib32",
        "/lib64",
        "/libx32",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/tmp",
        "/usr",
        "/var",
    }
)
_LINUX_PROTECTED_INSTALL_TREES: tuple[str, ...] = (
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib32",
    "/lib64",
    "/libx32",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/sys",
    "/usr",
)
if IS_WINDOWS:
    _WIN_PROTECTED_ROOTS, _WIN_PROTECTED_TREES = _build_windows_protected_paths()
    PROTECTED_INSTALL_ROOTS: frozenset[str] = _LINUX_PROTECTED_INSTALL_ROOTS | _WIN_PROTECTED_ROOTS
    PROTECTED_INSTALL_TREES: tuple[str, ...] = _LINUX_PROTECTED_INSTALL_TREES + _WIN_PROTECTED_TREES
else:
    PROTECTED_INSTALL_ROOTS = _LINUX_PROTECTED_INSTALL_ROOTS
    PROTECTED_INSTALL_TREES = _LINUX_PROTECTED_INSTALL_TREES


def install_root_marker(home: Path) -> Path:
    if IS_WINDOWS:
        return _windows_local_app_data(home) / "Kinaiya" / "config" / "install-root.json"
    return home / ".config/kinaiya/install-root.json"


def load_recorded_layout(home: Path) -> Layout | None:
    marker = install_root_marker(home)
    if is_reparse_point(marker):
        raise InstallError("Managed install location marker cannot be a symlink alias")
    if marker.exists():
        data = read_json(marker)
        if not isinstance(data, dict) or not isinstance(data.get("install"), str):
            raise InstallError("Malformed install location marker; preserve files for recovery")
        install_path = Path(data["install"])
        if is_reparse_point(install_path) or not _same_path(
            install_path.resolve(), os.path.abspath(install_path)
        ):
            raise InstallError("Recorded install root cannot use symlink aliases")
        layout_file = install_path / "layout.json"
        if not layout_file.exists():
            raise InstallError(
                "Recorded install root is missing layout metadata; preserve files for recovery"
            )
        saved = read_json(layout_file)
        try:
            layout = Layout(**{key: Path(value) for key, value in saved.items()})
        except (TypeError, ValueError):
            raise InstallError(
                "Invalid managed layout; preserve existing files for recovery"
            ) from None
        if not _same_path(layout.install, install_path):
            raise InstallError("Recorded install root does not match layout receipt")
        layout.validate()
        return layout
    default_marker = Layout.for_home(home).install / "layout.json"
    if is_reparse_point(default_marker):
        raise InstallError("Managed path alias is unsafe; refusing operation")
    if default_marker.exists():
        saved = read_json(default_marker)
        try:
            layout = Layout(**{key: Path(value) for key, value in saved.items()})
        except (TypeError, ValueError):
            raise InstallError(
                "Invalid managed layout; preserve existing files for recovery"
            ) from None
        layout.validate()
        return layout
    return None


def validate_install_root(
    candidate: Path | str, layout: Layout, *, home: Path | None = None
) -> Layout:
    if not isinstance(candidate, Path):
        candidate = Path(candidate)
    if not candidate.is_absolute() or any(ord(c) < 32 for c in str(candidate)):
        raise InstallError("Install location must be an absolute path without control characters")
    normalized = Path(os.path.abspath(candidate))
    if is_reparse_point(candidate) or not _same_path(candidate.resolve(), normalized):
        raise InstallError("Install location cannot use symlink aliases")
    if IS_WINDOWS:
        norm_win = os.path.normcase(str(normalized)).rstrip("\\/")
        protected_roots_win = {os.path.normcase(p).rstrip("\\/") for p in PROTECTED_INSTALL_ROOTS}
        protected_trees_win = tuple(
            os.path.normcase(p).rstrip("\\/") for p in PROTECTED_INSTALL_TREES if ":" in p
        )
        if (
            normalized.parent == normalized
            or norm_win in protected_roots_win
            or any(
                norm_win == tree or norm_win.startswith(tree + os.sep)
                for tree in protected_trees_win
            )
        ):
            raise InstallError(f"Refusing protected system root as install location: {normalized}")
        inferred_home = Path(os.path.normcase(os.path.abspath(home or layout.workspace.parent)))
        norm_path = Path(os.path.normcase(str(normalized)))
        if norm_path == inferred_home or norm_path in inferred_home.parents:
            raise InstallError("Install location cannot be the home directory or its parent")
    else:
        posix_str = normalized.as_posix()
        if posix_str in PROTECTED_INSTALL_ROOTS or any(
            posix_str == tree or posix_str.startswith(tree + "/")
            for tree in PROTECTED_INSTALL_TREES
        ):
            raise InstallError(f"Refusing protected system root as install location: {normalized}")
        inferred_home = Path(os.path.abspath(home or layout.config.parent.parent))
        if normalized == inferred_home or normalized in inferred_home.parents:
            raise InstallError("Install location cannot be the home directory or its parent")
    updated = Layout(
        normalized,
        layout.data,
        layout.config,
        layout.workspace,
        layout.cache,
        layout.bin,
    )
    updated.validate()
    if normalized.exists():
        if not normalized.is_dir():
            raise InstallError("Install location exists and is not a directory")
        if not os.access(normalized, os.R_OK | os.W_OK | os.X_OK):
            raise InstallError("Install location lacks read/write/execute permissions")
        verify_layout(updated, required=False)
    else:
        ancestor = next((p for p in normalized.parents if p.exists()), None)
        if ancestor is None or not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK):
            raise InstallError("Install location parent directory is not writable")
    return updated


def resolve_install_location(
    home: Path,
    *,
    base_layout: Layout | None = None,
    install_dir: Path | str | None = None,
    install_location: str | None = None,
    invoking_dir: Path | None = None,
    interactive: bool = False,
    tty: Any = None,
) -> tuple[Layout, bool]:
    if install_dir is not None and install_location is not None:
        raise InstallError("Specify either --install-dir or --install-location, not both")
    base = base_layout or Layout.for_home(home)
    default_install = base.data.parent / "install"
    recorded = base if (base.install / "layout.json").exists() else load_recorded_layout(home)
    explicit = install_dir if install_dir is not None else install_location
    if recorded is not None:
        if explicit is not None:
            raw = str(explicit)
            if raw == "default":
                requested = default_install
            elif raw == "current":
                if invoking_dir is None:
                    raise InstallError(
                        "Cannot infer current directory from a managed launcher; pass an explicit path"
                    )
                requested = invoking_dir
            else:
                requested = Path(raw)
            if not requested.is_absolute() or not _same_path(requested, recorded.install):
                raise InstallError(
                    f"Existing installation is recorded at {recorded.install}; refusing to relocate existing installation"
                )
        return validate_install_root(recorded.install, recorded, home=home), False
    if explicit is not None:
        raw = str(explicit)
        if raw == "default":
            candidate = default_install
        elif raw == "current":
            if invoking_dir is None:
                raise InstallError(
                    "Cannot infer current directory from a managed launcher; pass an explicit path"
                )
            candidate = invoking_dir
        else:
            candidate = Path(raw)
        return validate_install_root(candidate, base, home=home), False
    if not interactive or invoking_dir is None:
        return validate_install_root(default_install, base, home=home), False
    canonical_default = default_install.resolve()
    canonical_invoking = invoking_dir.resolve()
    if canonical_invoking == canonical_default:
        return validate_install_root(default_install, base, home=home), False
    tty.write(
        "Select Kinaiya install location:\n"
        f"  1) Default (recommended): {canonical_default}\n"
        f"  2) Current directory:     {canonical_invoking}\n"
        "Choose install location [1]: "
    )
    if hasattr(tty, "flush"):
        tty.flush()
    try:
        answer = tty.readline().strip().lower()
    except (KeyboardInterrupt, EOFError):
        tty.write("\n")
        if hasattr(tty, "flush"):
            tty.flush()
        raise InstallError(
            "Installation cancelled or invalid install location choice; select 1 (Default) or 2 (Current directory)"
        ) from None
    if answer in {"", "1", "default"}:
        return validate_install_root(default_install, base, home=home), False
    if answer == "yes":
        return validate_install_root(default_install, base, home=home), True
    if answer in {"2", "current"}:
        return validate_install_root(invoking_dir, base, home=home), False
    raise InstallError(
        "Installation cancelled or invalid install location choice; select 1 (Default) or 2 (Current directory)"
    )


def atomic_json(path, value):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    try:
        fd = open_nofollow(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            if IS_WINDOWS:
                harden_owner_only(fd)
            else:
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                fd = -1
                json.dump(value, stream, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if fd != -1:
                os.close(fd)
        atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def setup_artifact(release):
    from packages.distribution.releases import ReleaseError, select_artifact

    try:
        return select_artifact(release, "windows", "x86_64", role="setup")
    except ReleaseError as exc:
        raise InstallError(f"Release lacks Windows setup artifact: {exc}") from None


def desktop_artifact(release):
    from packages.distribution.releases import ReleaseError, select_artifact

    try:
        return select_artifact(release, "windows", "x86_64", role="desktop")
    except ReleaseError as exc:
        raise InstallError(f"Release lacks Windows desktop artifact: {exc}") from None


def source_artifact(release):
    if IS_WINDOWS:
        win_artifacts = [
            a
            for a in release["artifacts"]
            if a["platform"] == "windows"
            and a["architecture"] == "x86_64"
            and a["name"].endswith("-source.tar.gz")
        ]
        if len(win_artifacts) == 1:
            return win_artifacts[0]
        if len(win_artifacts) > 1:
            raise InstallError("Release contains multiple Windows source artifacts")
    artifacts = [
        a
        for a in release["artifacts"]
        if a["platform"] == "linux"
        and a["architecture"] == "any"
        and a["name"].endswith("-source.tar.gz")
    ]
    if len(artifacts) != 1:
        raise InstallError("Release must contain exactly one Linux host source artifact")
    return artifacts[0]


class _SourceTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        # This hook precedes stdlib PAX/GNU payload parsing and allocation.
        if self.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            raise InstallError(
                "Unsafe archive: only regular files/directories; extension headers refused"
            )
        # The private stdlib hook is intentionally absent from typeshed.
        return cast(Any, tarfile.TarInfo)._proc_member(self, archive)


def unpack_source(archive, destination, artifact):
    from packages.distribution.releases import ReleaseError, verify_artifact, verify_gzip_archive

    try:
        verify_artifact(archive, artifact)
        verify_gzip_archive(archive, 512 * 1024**2 + 20000 * 1024 + 10240)
    except ReleaseError:
        raise InstallError(
            "Source artifact integrity mismatch (size, SHA-256 or gzip stream)"
        ) from None
    destination.mkdir(mode=0o700)
    seen, total = set(), 0
    try:
        # Stream and bound members before extracting; never delegate path/link handling
        # to tar.extractall, and never allow links, devices, sparse or duplicate entries.
        with tarfile.open(archive, "r|gz", tarinfo=_SourceTarInfo) as tar:
            for member in tar:
                path = PurePosixPath(member.name)
                total += member.size
                if len(seen) >= 20000 or total > 512 * 1024**2:
                    raise InstallError("Source archive exceeds extraction limits")
                if (
                    not path.parts
                    or path.is_absolute()
                    or ".." in path.parts
                    or "\\" in member.name
                    or ":" in member.name
                    or any(ord(c) < 32 for c in member.name)
                    or not (member.isfile() or member.isdir())
                    or member.sparse
                    or member.name.rstrip("/") != str(path)
                ):
                    raise InstallError("Unsafe source archive member")
                if str(path) in seen:
                    raise InstallError("Duplicate source archive member")
                seen.add(str(path))
                target = destination.joinpath(*path.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True, mode=0o700)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with tar.extractfile(member) as incoming, target.open("xb") as outgoing:
                        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
                    target.chmod(0o700 if member.mode & 0o111 else 0o600)
    except (tarfile.TarError, OSError, EOFError):
        raise InstallError("Unsafe or malformed source archive; stage discarded") from None
    roots = (
        [destination] if (destination / "pyproject.toml").is_file() else list(destination.iterdir())
    )
    if (
        len(roots) != 1
        or not (roots[0] / "pyproject.toml").is_file()
        or not (roots[0] / "requirements-runtime.lock").is_file()
    ):
        raise InstallError("Source archive lacks project/runtime lock")
    return roots[0]


MAX_DESKTOP_FILES = 20000
MAX_DESKTOP_FILE_BYTES = 64 * 1024 * 1024
MAX_DESKTOP_TOTAL_BYTES = 512 * 1024 * 1024
_DOS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def _validate_pe_x86_64_file(path: Path, *, label: str = "Windows executable") -> bytes:
    if is_reparse_point(path) or not path.is_file():
        raise InstallError(f"Invalid {label}: must be a regular non-symlink file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_DESKTOP_FILE_BYTES + 1)
    if not raw or len(raw) > MAX_DESKTOP_FILE_BYTES:
        raise InstallError(f"{label} exceeds size bound")
    if len(raw) < 0x40 or raw[:2] != b"MZ":
        raise InstallError(f"{label} is not a valid PE executable")
    e_lfanew = struct.unpack_from("<I", raw, 0x3C)[0]
    if e_lfanew < 0x40 or e_lfanew + 24 > len(raw):
        raise InstallError(f"{label} has invalid PE header offset")
    if raw[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise InstallError(f"{label} lacks PE signature")
    machine = struct.unpack_from("<H", raw, e_lfanew + 4)[0]
    if machine != 0x8664:
        raise InstallError(f"{label} must target x86_64 (AMD64)")
    return raw


def _validate_desktop_member_name(name: str) -> PurePosixPath:
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 240
        or name.startswith(("/", "\\"))
        or "\\" in name
        or ":" in name
        or any(ord(c) < 32 for c in name)
    ):
        raise InstallError("Unsafe desktop archive member name")
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or name.rstrip("/") != str(path):
        raise InstallError("Unsafe desktop archive member path")
    for part in path.parts:
        if (
            part in ("", ".", "..")
            or len(part) > 100
            or part.startswith(".")
            or part.endswith((".", " "))
            or part.split(".")[0].upper() in _DOS_RESERVED_STEMS
            or not re.fullmatch(r"[a-zA-Z0-9_@+.-]+", part)
        ):
            raise InstallError("Unsafe desktop archive member component")
    return path


def unpack_desktop(
    desktop_zip: Path, destination: Path, artifact: dict[str, Any] | None = None
) -> Path:
    from packages.distribution.releases import ReleaseError, verify_artifact

    desktop_zip = Path(desktop_zip)
    if is_reparse_point(desktop_zip) or not desktop_zip.is_file():
        raise InstallError("Invalid desktop archive file")
    if artifact is not None:
        try:
            verify_artifact(desktop_zip, artifact)
        except ReleaseError:
            raise InstallError("Desktop artifact integrity mismatch (size or SHA-256)") from None
    else:
        zip_size = desktop_zip.stat().st_size
        if zip_size <= 0 or zip_size > MAX_DESKTOP_TOTAL_BYTES:
            raise InstallError("Desktop archive exceeds size bound")

    destination.mkdir(mode=0o700)
    if IS_WINDOWS:
        harden_owner_only(destination, is_dir=True, inherit_for_private_dir=True)

    seen_folded: set[str] = set()
    extracted_files: set[str] = set()
    total_bytes = 0
    try:
        with desktop_zip.open("rb") as raw_stream, zipfile.ZipFile(raw_stream, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_DESKTOP_FILES:
                raise InstallError("Desktop archive exceeds entry count bound")
            for info in infos:
                if info.flag_bits & 0x1:
                    raise InstallError("Encrypted desktop archive entries are refused")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise InstallError("Unsupported desktop archive compression method")
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise InstallError("Desktop archive symlink entries are refused")
                if unix_mode not in (0, 0o100000, 0o040000):
                    raise InstallError("Unsupported desktop archive member type")

                raw_stream.seek(info.header_offset)
                lhdr = raw_stream.read(30)
                if len(lhdr) != 30:
                    raise InstallError("Truncated desktop archive local header")
                (
                    sig,
                    _ver,
                    l_flags,
                    l_method,
                    _mtime,
                    _mdate,
                    l_crc,
                    l_comp,
                    l_uncomp,
                    l_nlen,
                    _xlen,
                ) = struct.unpack("<IHHHHHIIIHH", lhdr)
                if sig != 0x04034B50:
                    raise InstallError("Invalid desktop archive local header signature")
                if l_flags != info.flag_bits or l_method != info.compress_type:
                    raise InstallError("Desktop archive local/central metadata mismatch")
                if (info.flag_bits & 0x08) == 0 and (
                    l_crc != info.CRC or l_comp != info.compress_size or l_uncomp != info.file_size
                ):
                    raise InstallError("Desktop archive local/central size or CRC mismatch")
                raw_name_bytes = raw_stream.read(l_nlen)
                if (
                    len(raw_name_bytes) != l_nlen
                    or b"\\" in raw_name_bytes
                    or b"\x00" in raw_name_bytes
                ):
                    raise InstallError("Unsafe desktop archive local header filename")

                if info.is_dir():
                    if info.file_size != 0 or unix_mode == 0o100000:
                        raise InstallError("Invalid desktop archive directory entry")
                    stripped = info.filename.rstrip("/")
                    if stripped:
                        path = _validate_desktop_member_name(stripped)
                        target_dir = destination.joinpath(*path.parts)
                        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    continue

                path = _validate_desktop_member_name(info.filename)
                folded = str(path).casefold()
                if folded in seen_folded:
                    raise InstallError("Desktop archive member case collision")
                seen_folded.add(folded)
                if info.file_size < 0 or info.file_size > MAX_DESKTOP_FILE_BYTES:
                    raise InstallError("Desktop archive file exceeds size bound")

                target = destination.joinpath(*path.parts)
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                running_crc = 0
                member_bytes = 0
                with zf.open(info, "r") as incoming, target.open("xb") as outgoing:
                    while True:
                        chunk = incoming.read(
                            min(1024 * 1024, MAX_DESKTOP_FILE_BYTES - member_bytes + 1)
                        )
                        if not chunk:
                            break
                        member_bytes += len(chunk)
                        total_bytes += len(chunk)
                        if (
                            member_bytes > MAX_DESKTOP_FILE_BYTES
                            or total_bytes > MAX_DESKTOP_TOTAL_BYTES
                        ):
                            raise InstallError("Desktop archive exceeds decompression bounds")
                        running_crc = zlib.crc32(chunk, running_crc)
                        outgoing.write(chunk)
                if member_bytes != info.file_size or (running_crc & 0xFFFFFFFF) != info.CRC:
                    raise InstallError("Desktop archive member size or CRC-32 mismatch")
                if IS_WINDOWS:
                    harden_owner_only(target)
                else:
                    target.chmod(0o700 if path.suffix in {".exe", ".dll"} else 0o600)
                extracted_files.add(str(path))
    except InstallError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, zlib.error):
        raise InstallError("Unsafe or malformed desktop archive; stage discarded") from None

    required = {"kinaiya_flutter.exe", "flutter_windows.dll", "data/icudtl.dat", "data/app.so"}
    if not required <= extracted_files or not any(
        name.startswith("data/flutter_assets/") for name in extracted_files
    ):
        raise InstallError("Desktop archive lacks required Flutter runtime files")
    return destination


def prepare_runtime(generation, source):
    from services.distribution.stage_progress import current_reporter

    python = generation / ("runtime/Scripts/python.exe" if IS_WINDOWS else "runtime/bin/python")
    commands = [
        [sys.executable, "-m", "venv", str(generation / "runtime")],
        [
            str(python),
            "-m",
            "pip",
            "--isolated",
            "install",
            "--index-url",
            "https://pypi.org/simple",
            "--no-input",
            "--require-hashes",
            "--only-binary=:all:",
            "--disable-pip-version-check",
            "-r",
            str(source / "requirements-runtime.lock"),
        ],
        [
            str(python),
            "-c",
            "import services.launcher\n"
            "import services.agent\n"
            "import services.session.api\n"
            "from websockets.asyncio.client import connect",
        ],
    ]
    reporter = current_reporter()
    for index, command in enumerate(commands):
        try:
            proc = subprocess.run(command, cwd=source, check=True, capture_output=True, timeout=600)
            if reporter is not None and proc is not None:
                reporter.log_subprocess(
                    "staging",
                    command,
                    getattr(proc, "returncode", 0),
                    getattr(proc, "stdout", None),
                    getattr(proc, "stderr", None),
                )
        except (OSError, subprocess.SubprocessError) as exc:
            if reporter is not None:
                reporter.log_subprocess(
                    "staging",
                    command,
                    getattr(exc, "returncode", 1),
                    getattr(exc, "stdout", None),
                    getattr(exc, "stderr", str(exc)),
                )
            raise InstallError(
                f"Runtime stage {index + 1} failed; current install unchanged. Check Python venv, network and locked wheel availability"
            ) from None


def ports_busy():
    for port in range(8760, 8766):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
    return False


def _install_processes_busy(install_root: Path) -> bool:
    """Detect running processes whose image path resides under layout.install."""
    if not IS_WINDOWS or not install_root.exists():
        return False
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    th32cs_snapprocess = 0x00000002
    process_query_limited_information = 0x1000
    invalid_handle = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if snap == invalid_handle or not snap:
        return False

    norm_root = os.path.normcase(os.path.abspath(install_root)).rstrip("\\/")
    self_pid = os.getpid()
    parent_pid = os.getppid()
    parent_map: dict[int, int] = {}
    inside_install: list[tuple[int, Path]] = []

    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            ppid = int(entry.th32ParentProcessID)
            if pid > 0:
                parent_map[pid] = ppid
            if pid > 0 and pid != self_pid:
                proc_handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
                if proc_handle:
                    try:
                        buf = ctypes.create_unicode_buffer(1024)
                        buf_len = wintypes.DWORD(len(buf))
                        if kernel32.QueryFullProcessImageNameW(
                            proc_handle, 0, buf, ctypes.byref(buf_len)
                        ):
                            norm_img = os.path.normcase(os.path.abspath(buf.value))
                            if norm_img == norm_root or norm_img.startswith(norm_root + os.sep):
                                inside_install.append((pid, Path(norm_img)))
                    finally:
                        kernel32.CloseHandle(proc_handle)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)

    setup_bin = install_root / "kinaiya-setup.exe"
    parent_is_venv_shim = any(
        pid == parent_pid
        and img_path.name in {"python.exe", "pythonw.exe"}
        and "runtime" in img_path.parts
        for pid, img_path in inside_install
    )
    grandparent_pid = parent_map.get(parent_pid, 0) if parent_is_venv_shim else 0
    for pid, img_path in inside_install:
        is_parent_venv_shim = (
            pid == parent_pid
            and img_path.name in {"python.exe", "pythonw.exe"}
            and "runtime" in img_path.parts
        )
        is_parent_setup = pid == parent_pid and _same_path(img_path, setup_bin)
        is_grandparent_setup = (
            parent_is_venv_shim
            and grandparent_pid > 0
            and pid == grandparent_pid
            and _same_path(img_path, setup_bin)
        )
        if not (is_parent_venv_shim or is_parent_setup or is_grandparent_setup):
            return True
    return False


def _is_mutation_busy(layout: Layout, busy) -> bool:
    if busy():
        return True
    if busy is ports_busy and _install_processes_busy(layout.install):
        return True
    return False


def read_json(path):
    if is_reparse_point(path) or not path.is_file() or path.stat().st_size > 4 * 1024**2:
        raise InstallError(
            "Missing, oversized or aliased managed metadata; preserve files for recovery"
        )
    try:
        with path.open(encoding="utf-8") as stream:
            return json.load(stream)
    except (ValueError, UnicodeError, RecursionError):
        raise InstallError("Malformed managed metadata; preserve files for recovery") from None


def verify_layout(layout, *, required=True):
    layout.validate()
    checked_names = (
        "layout.json",
        "generations",
        "runtime.lock",
        "pending.json",
        "recovery.json",
        CURRENT_POINTER_FILENAME,
        "kinaiya-setup.exe",
        "shell-integration.json",
    )
    for name in checked_names:
        path = layout.install / name
        if is_reparse_point(path) or (
            path.exists() and not _same_path(path.resolve(), os.path.abspath(path))
        ):
            raise InstallError("Managed path alias is unsafe; refusing operation")
    marker = layout.install / "layout.json"
    expected = {key: str(value) for key, value in asdict(layout).items()}
    if marker.exists():
        if read_json(marker) != expected:
            raise InstallError("Saved layout differs; preserve existing data and configuration")
    elif required or (layout.install.exists() and any(layout.install.iterdir())):
        raise InstallError("Refusing unmanaged installation directory")


def inventory(source):
    result = {}
    for path in sorted(source.rglob("*")):
        if is_reparse_point(path):
            raise InstallError("Installed source was modified with an unsafe alias")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            with path.open("rb") as stream:
                result[path.relative_to(source).as_posix()] = hashlib.file_digest(
                    stream, "sha256"
                ).hexdigest()
    return result


def active_generation_dir(layout: Layout) -> Path | None:
    """Resolve the active generation directory from current.json (Windows) or current symlink (Linux)."""
    generations_dir = layout.install / "generations"
    if IS_WINDOWS:
        if is_reparse_point(generations_dir):
            raise InstallError("Current installation pointer is unmanaged")
        pointer = layout.install / CURRENT_POINTER_FILENAME
        if not os.path.lexists(pointer):
            return None
        if is_reparse_point(pointer) or not pointer.is_file():
            raise InstallError("Current installation pointer is unmanaged")
        data = read_json(pointer)
        if (
            not isinstance(data, dict)
            or type(data.get("schema_version")) is not int
            or data.get("schema_version") != 1
        ):
            raise InstallError("Current installation pointer is unmanaged")
        gen_id = data.get("generation")
        if not isinstance(gen_id, str) or not re.fullmatch(r"[0-9a-f]{32}", gen_id):
            raise InstallError("Current installation pointer is unmanaged")
        generation = generations_dir / gen_id
        if is_reparse_point(generation):
            raise InstallError("Current installation pointer is unmanaged")
        return generation
    current = layout.install / "current"
    if not os.path.lexists(current):
        return None
    if not current.is_symlink():
        raise InstallError("Current installation pointer is unmanaged")
    generation = current.resolve()
    if generation.parent != generations_dir:
        raise InstallError("Current installation pointer is unmanaged")
    return generation


def _switch_active_generation(layout: Layout, generation: Path) -> None:
    if IS_WINDOWS:
        atomic_json(
            layout.install / CURRENT_POINTER_FILENAME,
            {"generation": generation.name, "schema_version": 1},
        )
        return
    link = layout.install / (".current-" + uuid.uuid4().hex)
    link.symlink_to(generation, target_is_directory=True)
    os.replace(link, layout.install / "current")


def generation_receipt(layout, generation):
    if (
        not re.fullmatch(r"[0-9a-f]{32}", generation.name)
        or not _same_path(generation.parent, layout.install / "generations")
        or is_reparse_point(generation)
        or not _same_path(generation.resolve(), generation)
    ):
        raise InstallError("Generation is unmanaged or an unsafe alias")
    receipt = read_json(generation / "receipt.json")
    launch_name = "launch.cmd" if IS_WINDOWS else "launch"
    launch_path = generation / launch_name
    try:
        validate_release(receipt["release"])
        source = generation / receipt["source"]
        if (
            not source.is_dir()
            or not source.resolve().is_relative_to(generation.resolve())
            or not _same_path(source.resolve(), source)
            or inventory(source) != receipt["inventory"]
            or is_reparse_point(launch_path)
            or hashlib.sha256(launch_path.read_bytes()).hexdigest() != receipt["launch_sha256"]
        ):
            raise InstallError("Installed source/launcher was locally modified; refusing update")
        if "desktop_inventory" in receipt:
            expected_desktop = receipt["desktop_inventory"]
            if not isinstance(expected_desktop, dict):
                raise InstallError("Invalid desktop inventory metadata")
            desktop_dir = generation / "desktop"
            if (
                not desktop_dir.is_dir()
                or is_reparse_point(desktop_dir)
                or not desktop_dir.resolve().is_relative_to(generation.resolve())
                or not _same_path(desktop_dir.resolve(), desktop_dir)
                or inventory(desktop_dir) != expected_desktop
            ):
                raise InstallError("Installed desktop files were locally modified; refusing update")
        if "setup_sha256" in receipt:
            expected_setup_sha = receipt["setup_sha256"]
            if not isinstance(expected_setup_sha, str) or not re.fullmatch(
                r"[0-9a-f]{64}", expected_setup_sha
            ):
                raise InstallError("Invalid setup executable digest metadata")
            gen_setup_bin = generation / "setup" / "kinaiya-setup.exe"
            active_gen = active_generation_dir(layout)
            is_active = active_gen is not None and _same_path(active_gen, generation)
            if os.path.lexists(gen_setup_bin):
                if (
                    is_reparse_point(gen_setup_bin)
                    or not gen_setup_bin.is_file()
                    or hashlib.sha256(gen_setup_bin.read_bytes()).hexdigest() != expected_setup_sha
                ):
                    raise InstallError(
                        "Installed setup binary was locally modified; refusing update"
                    )
            if is_active or not os.path.lexists(gen_setup_bin):
                setup_bin = layout.install / "kinaiya-setup.exe"
                if (
                    is_reparse_point(setup_bin)
                    or not setup_bin.is_file()
                    or hashlib.sha256(setup_bin.read_bytes()).hexdigest() != expected_setup_sha
                ):
                    raise InstallError(
                        "Installed setup binary was locally modified; refusing update"
                    )
    except (KeyError, TypeError, ValueError):
        raise InstallError("Invalid generation metadata; preserve files for recovery") from None
    return receipt


def current_receipt(layout):
    if not layout.install.exists():
        return None
    verify_layout(layout)
    generation = active_generation_dir(layout)
    if generation is None:
        return None
    return generation_receipt(layout, generation)


def update_plan(current, target):
    validate_release(target)
    if target["min_updater"] > 1 or not target["protocol_min"] <= 1 <= target["protocol_max"]:
        raise InstallError("Target needs a newer updater or unsupported protocol")
    if current is None:
        if target["state_schema"] != 1:
            raise InstallError("Unsupported initial state schema")
        return "install"
    old = current["release"]
    if target["state_schema"] != old["state_schema"]:
        raise InstallError(
            "State schema change requires a validated migration/backup restore; refused"
        )
    if target["build_number"] < old["build_number"]:
        raise InstallError("Target is older; downgrade refused without proven schema-safe rollback")
    if target["build_number"] == old["build_number"]:
        if target != old:
            raise InstallError("Conflicting immutable build identity")
        return "current"
    return "update"


@contextmanager
def operation_lock(path, *, shared=False):
    if is_reparse_point(path):
        raise InstallError("Operation lock cannot be an alias")
    existed = os.path.lexists(path)
    descriptor = open_nofollow(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if IS_WINDOWS:
            if not existed:
                harden_owner_only(descriptor)
            else:
                try:
                    verify_owner_only(descriptor, label=str(path))
                except SecurityBoundaryError:
                    if not is_upgradeable_owner_fd(descriptor):
                        raise InstallError("Operation lock has unsafe permissions") from None
                    harden_owner_only(descriptor)
        try:
            lock_fd(descriptor, exclusive=not shared, nonblocking=True)
        except OSError:
            raise InstallError(
                "Managed services or another update are busy; stop/retry explicitly"
            ) from None
        try:
            yield
        finally:
            unlock_fd(descriptor)
    finally:
        os.close(descriptor)


def validate_release(release):
    # Shared #262 contract: no independent permissive installer metadata parser.
    from packages.distribution.releases import ReleaseError, validate_manifest

    try:
        return validate_manifest(release)
    except ReleaseError as exc:
        raise InstallError(f"Invalid release metadata: {exc}") from None


def install_release(
    layout,
    release,
    archive,
    *,
    prepare=prepare_runtime,
    busy=ports_busy,
    desktop_zip=None,
    setup_exe=None,
    desktop_launcher_exe=None,
):
    validate_release(release)
    verify_layout(layout, required=False)
    marker = layout.install / "layout.json"
    ensure_owner_dir(layout.install, inherit_children=IS_WINDOWS)
    if not marker.exists():
        atomic_json(marker, {key: str(value) for key, value in asdict(layout).items()})
    with operation_lock(layout.install / "runtime.lock"):
        return _install_release(
            layout,
            release,
            archive,
            prepare=prepare,
            busy=busy,
            desktop_zip=desktop_zip,
            setup_exe=setup_exe,
            desktop_launcher_exe=desktop_launcher_exe,
        )


def stage_runtime(
    layout: Layout,
    release: dict[str, Any],
    *,
    archive: Path | str | None = None,
    source_dir: Path | str | None = None,
    desktop_zip: Path | str | None = None,
    setup_exe: Path | str | None = None,
    desktop_launcher_exe: Path | str | None = None,
    prepare=prepare_runtime,
    busy=ports_busy,
) -> dict[str, Any]:
    """Single authoritative runtime, desktop, setup, and launcher staging entrypoint."""
    if archive is None and source_dir is None:
        raise InstallError("stage_runtime requires either 'archive' or 'source_dir'")
    validate_release(release)
    verify_layout(layout, required=False)
    marker = layout.install / "layout.json"
    ensure_owner_dir(layout.install, inherit_children=IS_WINDOWS)
    if not marker.exists():
        atomic_json(marker, {key: str(value) for key, value in asdict(layout).items()})
    with operation_lock(layout.install / "runtime.lock"):
        _install_release(
            layout,
            release,
            archive,
            source_dir=source_dir,
            prepare=prepare,
            busy=busy,
            desktop_zip=desktop_zip,
            setup_exe=setup_exe,
            desktop_launcher_exe=desktop_launcher_exe,
        )
        active_gen = active_generation_dir(layout)
        assert active_gen is not None
        return {
            "generation": active_gen.name,
            "release": release,
            "desktop_staged": (active_gen / "desktop" / "kinaiya_flutter.exe").is_file(),
            "setup_staged": (layout.install / "kinaiya-setup.exe").is_file(),
            "launcher_staged": (layout.bin / "kinaiya-desktop.exe").is_file(),
        }


def _batch_escape(value: Path | str) -> str:
    return str(value).replace("%", "%%")


def launcher_text(layout):
    if IS_WINDOWS:
        # Resolve current.json + receipt.json without `cmd.exe` `call` so `%*`
        # metacharacters (&, |, ^, quotes) pass verbatim to python.exe.
        ps_script = (
            "$ErrorActionPreference='Stop';"
            "$ProgressPreference='SilentlyContinue';"
            "$r=$env:KINAIYA_INSTALL_ROOT;"
            "$ci=Get-Item -LiteralPath (Join-Path $r 'current.json') -Force;"
            "if(($ci.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){exit 2};"
            "$c=Get-Content -Raw -LiteralPath $ci.FullName | ConvertFrom-Json;"
            "if($c.schema_version -ne 1 -or $c.generation -notmatch '^[0-9a-f]{32}$'){exit 2};"
            "$g=Join-Path (Join-Path $r 'generations') $c.generation;"
            "$gi=Get-Item -LiteralPath $g -Force;"
            "if(($gi.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){exit 2};"
            "$ri=Get-Item -LiteralPath (Join-Path $g 'receipt.json') -Force;"
            "if(($ri.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){exit 3};"
            "$rc=Get-Content -Raw -LiteralPath $ri.FullName | ConvertFrom-Json;"
            "$s=[string]$rc.source;"
            "if([string]::IsNullOrWhiteSpace($s) -or $s.Contains('..') -or [IO.Path]::IsPathRooted($s)){exit 3};"
            "$gf=[IO.Path]::GetFullPath($g);"
            "$sp=[IO.Path]::GetFullPath((Join-Path $gf $s));"
            "if(-not $sp.StartsWith($gf+[IO.Path]::DirectorySeparatorChar)){exit 3};"
            "Write-Output ($gf + '|' + $sp)"
        )
        ps_b64 = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        # Read parent cmd.exe PEB CommandLine when invoked via CreateProcess/.cmd so
        # %ENVVAR% literals (e.g. %PATH%) and quoted metacharacters arrive verbatim
        # without cmd.exe %* expansion, falling back to %* (sys.argv[1:]) otherwise.
        py_shim = (
            "import ctypes,os,runpy,shutil,sys\n"
            "from ctypes import wintypes as w\n"
            "def _parse_cl(cl,s,sh,k32):\n"
            " iq=False;hs=False;i=0;n=len(cl)\n"
            " while i<n and cl[i].isspace():i+=1\n"
            " while i<n:\n"
            "  c=cl[i]\n"
            "  if c=='\"':iq=not iq\n"
            "  elif not iq and c.isspace():break\n"
            "  i+=1\n"
            " ac=None\n"
            " while i<n:\n"
            "  while i<n and cl[i].isspace():i+=1\n"
            "  if i>=n:break\n"
            "  t=cl[i:i+2].lower()\n"
            "  if t=='/s' and (i+2==n or cl[i+2].isspace()):hs=True;i+=2;continue\n"
            "  if t in ('/c','/k') and (i+2==n or cl[i+2].isspace()):ac=cl[i+2:].lstrip();break\n"
            "  if cl[i]=='/':\n"
            "   i+=1\n"
            "   while i<n and not cl[i].isspace():i+=1\n"
            "   continue\n"
            "  break\n"
            " if ac is None:return None\n"
            " rm=ac.rstrip()\n"
            " if (hs and rm.startswith('\"') and rm.endswith('\"')) or (rm.startswith('\"\"') and rm.endswith('\"')) or (rm.startswith('\"') and rm.endswith('\"') and rm.count('\"')==2):rm=rm[1:-1]\n"
            " iq=False;j=0;rn=len(rm)\n"
            " while j<rn and rm[j].isspace():j+=1\n"
            " while j<rn:\n"
            "  c=rm[j]\n"
            "  if c=='\"':iq=not iq\n"
            "  elif not iq and c.isspace():break\n"
            "  j+=1\n"
            " tl=rm[j:];iq=False;bs=0\n"
            " for c in tl:\n"
            "  if c=='\\\\':bs+=1\n"
            "  elif c=='\"':\n"
            "   if (bs&1)==0:iq=not iq\n"
            "   bs=0\n"
            "  else:\n"
            "   bs=0\n"
            "   if not iq and c in '&|<>':return None\n"
            " acnt=ctypes.c_int(0);aptr=sh.CommandLineToArgvW(rm,ctypes.byref(acnt))\n"
            " if not aptr:return None\n"
            " try:pa=[aptr[k] for k in range(acnt.value)]\n"
            " finally:k32.LocalFree(aptr)\n"
            " if not pa:return None\n"
            " sn=os.path.normcase(os.path.abspath(s));a0=pa[0]\n"
            " if os.path.isabs(a0):ok=os.path.normcase(os.path.abspath(a0))==sn\n"
            " else:\n"
            "  fw=shutil.which(a0)\n"
            "  ok=(fw is not None and os.path.normcase(os.path.abspath(fw))==sn) or (os.path.splitext(os.path.basename(a0))[0].casefold()==os.path.splitext(os.path.basename(s))[0].casefold())\n"
            " return pa[1:] if ok else None\n"
            "def _raw_args():\n"
            " s=os.environ.get('KINAIYA_CMD','')\n"
            " if not s or sys.maxsize<=2**32:return None\n"
            " try:\n"
            "  k32=ctypes.WinDLL('kernel32',use_last_error=True)\n"
            "  nt=ctypes.WinDLL('ntdll')\n"
            "  sh=ctypes.WinDLL('shell32',use_last_error=True)\n"
            "  k32.OpenProcess.argtypes=[w.DWORD,w.BOOL,w.DWORD];k32.OpenProcess.restype=w.HANDLE\n"
            "  k32.CloseHandle.argtypes=[w.HANDLE];k32.CloseHandle.restype=w.BOOL\n"
            "  k32.ReadProcessMemory.argtypes=[w.HANDLE,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_size_t,ctypes.POINTER(ctypes.c_size_t)]\n"
            "  k32.ReadProcessMemory.restype=w.BOOL\n"
            "  nt.NtQueryInformationProcess.argtypes=[w.HANDLE,ctypes.c_int,ctypes.c_void_p,w.ULONG,ctypes.POINTER(w.ULONG)]\n"
            "  nt.NtQueryInformationProcess.restype=ctypes.c_long\n"
            "  sh.CommandLineToArgvW.argtypes=[w.LPCWSTR,ctypes.POINTER(ctypes.c_int)]\n"
            "  sh.CommandLineToArgvW.restype=ctypes.POINTER(w.LPWSTR)\n"
            "  k32.LocalFree.argtypes=[w.HLOCAL];k32.LocalFree.restype=w.HLOCAL\n"
            "  pid=os.getppid()\n"
            "  for _ in range(3):\n"
            "   if not pid:break\n"
            "   h=k32.OpenProcess(0x1010,False,pid)\n"
            "   if not h:break\n"
            "   cl=None;npid=0\n"
            "   try:\n"
            "    pbi=(ctypes.c_void_p*6)()\n"
            "    if nt.NtQueryInformationProcess(h,0,pbi,ctypes.sizeof(pbi),None)==0 and pbi[1]:\n"
            "     npid=pbi[5] or 0\n"
            "     pp=ctypes.c_void_p()\n"
            "     if k32.ReadProcessMemory(h,ctypes.c_void_p(pbi[1]+0x20),ctypes.byref(pp),8,None) and pp.value:\n"
            "      us=(w.USHORT*2)();pb=ctypes.c_void_p()\n"
            "      if k32.ReadProcessMemory(h,ctypes.c_void_p(pp.value+0x70),us,4,None) and k32.ReadProcessMemory(h,ctypes.c_void_p(pp.value+0x78),ctypes.byref(pb),8,None) and pb.value:\n"
            "       nc=us[0]//2\n"
            "       if 0<nc<=65535:\n"
            "        buf=ctypes.create_unicode_buffer(nc)\n"
            "        if k32.ReadProcessMemory(h,pb,buf,us[0],None):cl=buf.value\n"
            "   finally:k32.CloseHandle(h)\n"
            "   if cl:\n"
            "    res=_parse_cl(cl,s,sh,k32)\n"
            "    if res is not None:return res\n"
            "   pid=npid\n"
            "  return None\n"
            " except Exception:return None\n"
            "ex=_raw_args()\n"
            "if ex is None:ex=sys.argv[1:]\n"
            "os.chdir(os.environ['KINAIYA_SRC'])\n"
            "sys.argv=['services.launcher','--data-dir',os.environ['KINAIYA_DATA'],'--config',os.environ['KINAIYA_CONFIG'],'--workspace',os.environ['KINAIYA_WORKSPACE'],*ex]\n"
            "runpy.run_module('services.launcher',run_name='__main__',alter_sys=True)\n"
        )
        py_b64 = base64.b64encode(py_shim.encode("ascii")).decode("ascii")
        ps_finalize = (
            "$ErrorActionPreference='Stop';"
            "$ProgressPreference='SilentlyContinue';"
            "$r=$env:KINAIYA_INSTALL_ROOT;"
            "$c=Join-Path $r 'current.json';"
            "if(Test-Path -LiteralPath $c){exit 2};"
            "$m=Join-Path $r '.uninstall-finalize.json';"
            "$mi=Get-Item -LiteralPath $m -Force;"
            "if(($mi.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){exit 2};"
            "$f=Get-Content -Raw -LiteralPath $mi.FullName | ConvertFrom-Json;"
            "if($f.schema_version -ne 1 -or $f.generation -notmatch '^[0-9a-f]{32}$'){exit 2};"
            "$exp=[IO.Path]::GetFullPath((Join-Path (Join-Path $r 'generations') $f.generation)).TrimEnd('\\');"
            "$cur=[IO.Path]::GetFullPath($env:KINAIYA_GEN).TrimEnd('\\');"
            "if($exp -ne $cur){exit 2};"
            "$g=Join-Path $r 'generations';"
            "if(Test-Path -LiteralPath $g){"
            "$gi=Get-Item -LiteralPath $g -Force;"
            "if(($gi.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0){exit 3};"
            "$ok=$false;"
            "for($i=0;$i -lt 20;$i++){"
            "try{[IO.Directory]::Delete($g,$true);$ok=$true;break}"
            "catch{Start-Sleep -Milliseconds 100}"
            "};"
            "if(-not $ok){exit 4}"
            "};"
            "Remove-Item -LiteralPath $mi.FullName -Force;"
            "exit 0"
        )
        ps_finalize_b64 = base64.b64encode(ps_finalize.encode("utf-16-le")).decode("ascii")
        return (
            "@echo off\r\n"
            "setlocal\r\n"
            'set "KINAIYA_CMD=%~f0"\r\n'
            f'set "KINAIYA_INSTALL_ROOT={_batch_escape(layout.install)}"\r\n'
            f'set "KINAIYA_DATA={_batch_escape(layout.data)}"\r\n'
            f'set "KINAIYA_CONFIG={_batch_escape(layout.config)}"\r\n'
            f'set "KINAIYA_WORKSPACE={_batch_escape(layout.workspace)}"\r\n'
            'for /f "usebackq tokens=1,2 delims=|" %%A in '
            '(`"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
            f"-NoProfile -NonInteractive -EncodedCommand {ps_b64}`) do (\r\n"
            '    set "KINAIYA_GEN=%%A"\r\n'
            '    set "KINAIYA_SRC=%%B"\r\n'
            ")\r\n"
            "if not defined KINAIYA_GEN exit /b 1\r\n"
            "if not defined KINAIYA_SRC exit /b 1\r\n"
            'set "PYTHONPATH=%KINAIYA_SRC%"\r\n'
            f'set "KINAIYA_SHIM={py_b64}"\r\n'
            '"%KINAIYA_GEN%\\runtime\\Scripts\\python.exe" -X utf8 '
            "-c \"import base64,os;exec(base64.b64decode(os.environ.pop('KINAIYA_SHIM')))\" %*\r\n"
            'set "KINAIYA_RC=%ERRORLEVEL%"\r\n'
            'if "%KINAIYA_RC%"=="0" if not exist "%KINAIYA_INSTALL_ROOT%\\current.json" '
            'if exist "%KINAIYA_INSTALL_ROOT%\\.uninstall-finalize.json" '
            "goto :_kinaiya_finalize\r\n"
            "exit /b %KINAIYA_RC%\r\n"
            ":_kinaiya_finalize\r\n"
            'cd /d "%KINAIYA_INSTALL_ROOT%" 2>nul\r\n'
            '"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" '
            f"-NoProfile -NonInteractive -EncodedCommand {ps_finalize_b64}\r\n"
            "if errorlevel 1 exit /b 1\r\n"
            '(goto) 2>nul & del /f /q "%~f0" & exit /b 0\r\n'
        )
    return "#!/bin/sh\nexec " + shlex.quote(str(layout.install / "current/launch")) + ' "$@"\n'


def _launch_wrapper_text(layout: Layout, generation: Path, source: Path) -> str:
    if IS_WINDOWS:
        py = generation / "runtime" / "Scripts" / "python.exe"
        return (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "PYTHONPATH={_batch_escape(source)}"\r\n'
            f'set "KINAIYA_INSTALL_ROOT={_batch_escape(layout.install)}"\r\n'
            f'cd /d "{_batch_escape(source)}" || exit /b 1\r\n'
            f'"{_batch_escape(py)}" -X utf8 -m services.launcher '
            f'--data-dir "{_batch_escape(layout.data)}" '
            f'--config "{_batch_escape(layout.config)}" '
            f'--workspace "{_batch_escape(layout.workspace)}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
        )
    return (
        "#!/bin/sh\nset -eu\n"
        + f"cd {shlex.quote(str(source))}\n"
        + f"export PYTHONPATH={shlex.quote(str(source))}\n"
        + f"export KINAIYA_INSTALL_ROOT={shlex.quote(str(layout.install))}\n"
        + "exec "
        + shlex.quote(str(generation / "runtime/bin/python"))
        + " -m services.launcher --data-dir "
        + shlex.quote(str(layout.data))
        + " --config "
        + shlex.quote(str(layout.config))
        + " --workspace "
        + shlex.quote(str(layout.workspace))
        + ' "$@"\n'
    )


def _stage_verified_source_dir(
    source_dir: Path, destination: Path, release: dict[str, Any]
) -> Path:
    source_dir = Path(source_dir)
    if is_reparse_point(source_dir) or not source_dir.is_dir():
        raise InstallError("Pre-extracted source path must be a non-symlink directory")
    ident_path = source_dir / "release-identity.json"
    inv_path = source_dir / "release-inventory.json"
    if not ident_path.is_file() or not inv_path.is_file():
        raise InstallError("Pre-extracted source lacks release-identity.json or inventory")
    ident = read_json(ident_path)
    if not isinstance(ident, dict) or any(
        ident.get(k) != v for k, v in release.items() if k != "artifacts"
    ):
        raise InstallError("Pre-extracted source identity mismatch")
    inv = read_json(inv_path)
    if not isinstance(inv, dict) or inv.get("source_sha") != release["source_sha"]:
        raise InstallError("Pre-extracted source inventory mismatch")
    inv_files = inv.get("files")
    if not isinstance(inv_files, list) or len(inv_files) > 20000:
        raise InstallError("Pre-extracted source inventory is invalid")
    expected_hashes: dict[str, str] = {}
    for entry in inv_files:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise InstallError("Malformed pre-extracted inventory entry")
        expected_hashes[entry["name"]] = str(entry.get("sha256") or "")

    actual_inv = inventory(source_dir)
    for rel_name, expected_sha in expected_hashes.items():
        if actual_inv.get(rel_name) != expected_sha:
            raise InstallError("Pre-extracted source file integrity mismatch")
    allowed_names = set(expected_hashes) | {"release-identity.json", "release-inventory.json"}
    if set(actual_inv) != allowed_names:
        raise InstallError("Pre-extracted source contains unexpected or missing files")

    destination.mkdir(mode=0o700)
    for rel_name in sorted(actual_inv):
        src_file = source_dir / rel_name
        dst_file = destination / rel_name
        dst_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(src_file, dst_file)
    return destination


def _sweep_stale_exe_temps(directory: Path) -> None:
    if not directory.is_dir() or is_reparse_point(directory):
        return
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for item in entries:
        if (
            item.name.startswith((".kinaiya-old-", ".kinaiya-uninstall-"))
            and item.name.endswith(".tmp")
            and not is_reparse_point(item)
            and item.is_file()
        ):
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass


def _is_parent_setup_binary(setup_bin: Path) -> bool:
    if not IS_WINDOWS:
        return False
    from ctypes import wintypes

    parent_pid = os.getppid()
    if parent_pid <= 0:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    proc = kernel32.OpenProcess(0x1000, False, parent_pid)
    if not proc:
        return False
    try:
        buf = ctypes.create_unicode_buffer(1024)
        buf_len = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(buf_len)):
            return _same_path(buf.value, setup_bin)
        return False
    finally:
        kernel32.CloseHandle(proc)


def _atomic_write_owner_binary(src: Path, dest: Path, raw_bytes: bytes) -> str:
    if is_reparse_point(dest):
        raise InstallError(f"Refusing to overwrite symlink/reparse target: {dest}")
    _sweep_stale_exe_temps(dest.parent)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    if dest.exists() and dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == digest:
        if IS_WINDOWS:
            harden_owner_only(dest)
        else:
            dest.chmod(0o700)
        return digest
    ensure_owner_dir(dest.parent, inherit_children=IS_WINDOWS)
    tmp_path = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    old_backup: Path | None = None
    try:
        fd = open_nofollow(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
        try:
            if IS_WINDOWS:
                harden_owner_only(fd)
            else:
                os.fchmod(fd, 0o700)
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                stream.write(raw_bytes)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            if fd != -1:
                os.close(fd)
        try:
            atomic_replace(tmp_path, dest)
        except PermissionError:
            if not IS_WINDOWS or not os.path.lexists(dest):
                raise
            old_backup = dest.with_name(f".kinaiya-old-{uuid.uuid4().hex}.tmp")
            os.replace(dest, old_backup)
            try:
                atomic_replace(tmp_path, dest)
            except BaseException:
                if os.path.lexists(old_backup) and not os.path.lexists(dest):
                    try:
                        os.replace(old_backup, dest)
                    except OSError:
                        pass
                raise
            try:
                old_backup.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        tmp_path.unlink(missing_ok=True)
    if IS_WINDOWS:
        harden_owner_only(dest)
    return digest


def _install_release(
    layout,
    release,
    archive,
    *,
    prepare,
    busy,
    source_dir=None,
    desktop_zip=None,
    setup_exe=None,
    desktop_launcher_exe=None,
):
    verify_layout(layout)
    _clear_stale_uninstall_finalize(layout)
    artifact = source_artifact(release)
    wrapper_name = "kinaiya.cmd" if IS_WINDOWS else "kinaiya"
    wrapper = layout.bin / wrapper_name
    wrapper_text = launcher_text(layout)
    if is_reparse_point(wrapper) or (
        wrapper.exists() and wrapper.read_bytes() != wrapper_text.encode("utf-8")
    ):
        raise InstallError("Refusing to overwrite an unrelated launcher")
    if (layout.install / "pending.json").exists():
        raise InstallError("An interrupted operation needs explicit recovery before update")
    if update_plan(current_receipt(layout), release) == "current":
        return release
    if _is_mutation_busy(layout, busy):
        raise InstallError("Services are busy; stop them explicitly. No process will be killed")
    ensure_owner_dir(layout.install, inherit_children=IS_WINDOWS)
    generations = layout.install / "generations"
    generations.mkdir(exist_ok=True)
    generation = generations / uuid.uuid4().hex
    generation.mkdir()
    pending = layout.install / "pending.json"
    atomic_json(pending, {"generation": generation.name, "phase": "staging"})
    switched = False
    try:
        if archive is not None:
            source = unpack_source(Path(archive), generation / "source", artifact)
        elif source_dir is not None:
            source = _stage_verified_source_dir(Path(source_dir), generation / "source", release)
        else:
            raise InstallError("Missing source archive or directory")
        prepare(generation, source)

        desktop_inventory: dict[str, str] | None = None
        if desktop_zip is not None:
            desktop_art = desktop_artifact(release)
            desktop_dir = unpack_desktop(Path(desktop_zip), generation / "desktop", desktop_art)
            desktop_inventory = inventory(desktop_dir)

        setup_bytes: bytes | None = None
        if setup_exe is not None:
            setup_path = Path(setup_exe)
            has_setup_art = any(
                a.get("platform") == "windows"
                and a.get("architecture") == "x86_64"
                and a.get("role") == "setup"
                for a in release["artifacts"]
            )
            if has_setup_art:
                from packages.distribution.releases import ReleaseError, verify_artifact

                try:
                    verify_artifact(setup_path, setup_artifact(release))
                except ReleaseError:
                    raise InstallError("Setup executable integrity mismatch") from None
            setup_bytes = _validate_pe_x86_64_file(setup_path, label="kinaiya-setup.exe")

        launcher_bytes: bytes | None = None
        launcher_src_path: Path | None = None
        if desktop_launcher_exe is not None:
            launcher_src_path = Path(desktop_launcher_exe)
            launcher_bytes = _validate_pe_x86_64_file(
                launcher_src_path, label="kinaiya-desktop.exe"
            )
        elif (generation / "desktop" / "kinaiya-desktop.exe").is_file():
            launcher_src_path = generation / "desktop" / "kinaiya-desktop.exe"
            launcher_bytes = _validate_pe_x86_64_file(
                launcher_src_path, label="kinaiya-desktop.exe"
            )

        launch = generation / ("launch.cmd" if IS_WINDOWS else "launch")
        text = _launch_wrapper_text(layout, generation, source)
        launch.write_bytes(text.encode("utf-8"))
        if IS_WINDOWS:
            harden_owner_only(launch)
        else:
            launch.chmod(0o700)

        setup_sha256: str | None = None
        if setup_bytes is not None:
            gen_setup_dir = generation / "setup"
            gen_setup_dir.mkdir(exist_ok=True)
            setup_sha256 = _atomic_write_owner_binary(
                Path(setup_exe), gen_setup_dir / "kinaiya-setup.exe", setup_bytes
            )
            _atomic_write_owner_binary(
                Path(setup_exe), layout.install / "kinaiya-setup.exe", setup_bytes
            )
        if launcher_bytes is not None and launcher_src_path is not None:
            _atomic_write_owner_binary(
                launcher_src_path, layout.bin / "kinaiya-desktop.exe", launcher_bytes
            )

        receipt_payload: dict[str, Any] = {
            "release": release,
            "source": str(source.relative_to(generation)).replace("\\", "/"),
            "inventory": inventory(source),
            "launch_sha256": hashlib.sha256(launch.read_bytes()).hexdigest(),
        }
        if desktop_inventory is not None:
            receipt_payload["desktop_inventory"] = desktop_inventory
        if setup_sha256 is not None:
            receipt_payload["setup_sha256"] = setup_sha256

        atomic_json(generation / "receipt.json", receipt_payload)
        atomic_json(
            layout.install / "layout.json",
            {key: str(value) for key, value in asdict(layout).items()},
        )
        ensure_owner_dir(layout.config.parent, inherit_children=IS_WINDOWS)
        atomic_json(
            layout.config.parent / "install-root.json",
            {"install": str(layout.install)},
        )
        layout.bin.mkdir(parents=True, exist_ok=True)
        wrapper = layout.bin / wrapper_name
        wrapper.write_bytes(wrapper_text.encode("utf-8"))
        if IS_WINDOWS:
            harden_owner_only(wrapper)
        else:
            wrapper.chmod(0o700)
        _switch_active_generation(layout, generation)
        switched = True
        pending.unlink()
        return release
    except BaseException:
        if switched:
            # A cleanup failure is not proof the switch failed. Retain the active
            # generation and journal so explicit recovery can reconcile it.
            raise InstallError(
                "Runtime switched; explicit recovery required to finish receipt cleanup"
            ) from None
        shutil.rmtree(generation)
        pending.unlink(missing_ok=True)
        raise


def remove_link(path):
    if os.name == "nt" and path.is_junction():
        path.rmdir()
    else:
        path.unlink()


def recover(layout, *, busy=ports_busy):
    verify_layout(layout)
    with operation_lock(layout.install / "runtime.lock"):
        verify_layout(layout)
        _clear_stale_uninstall_finalize(layout)
        if _is_mutation_busy(layout, busy):
            raise InstallError("Services are busy; stop them explicitly before recovery")
        pending = layout.install / "pending.json"
        if not pending.exists():
            return {"action": "nothing_to_recover"}
        state = read_json(pending)
        name = state.get("generation") if isinstance(state, dict) else None
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[0-9a-f]{32}", name)
            or state.get("phase") != "staging"
        ):
            raise InstallError(
                "Unrecognized interrupted operation; preserve metadata for manual recovery"
            )
        generation = layout.install / "generations" / name
        if is_reparse_point(generation) or not _same_path(generation.resolve(), generation):
            raise InstallError("Interrupted generation alias is unsafe")
        current_receipt(layout)  # Refuse any dirty or invalid active code.
        active = active_generation_dir(layout)
        if active is not None and _same_path(active, generation):
            generation_receipt(layout, generation)
            action = "completed_switch"
        else:
            if generation.exists():
                shutil.rmtree(generation)
            action = "discarded_stage"
        result = {
            "action": action,
            "generation": name,
            "database_restored": False,
            "tasks_replayed": False,
            "services_restarted": False,
        }
        atomic_json(layout.install / "recovery.json", result)
        pending.unlink()
        return result


def rollback(layout, name, *, busy=ports_busy):
    verify_layout(layout)
    if not re.fullmatch(r"[0-9a-f]{32}", name):
        raise InstallError("Select an exact retained generation ID from the install directory")
    with operation_lock(layout.install / "runtime.lock"):
        verify_layout(layout)
        if (layout.install / "pending.json").exists():
            raise InstallError("Resolve interrupted operation before rollback")
        if _is_mutation_busy(layout, busy):
            raise InstallError("Services are busy; stop them explicitly before rollback")
        current = current_receipt(layout)
        generation = layout.install / "generations" / name
        target = generation_receipt(layout, generation)
        if (
            current is None
            or current["release"]["state_schema"] != target["release"]["state_schema"]
        ):
            raise InstallError(
                "State schema mismatch; no validated database backup/restore is implemented"
            )
        update_plan(None, target["release"])
        pending = layout.install / "pending.json"
        atomic_json(pending, {"generation": name, "phase": "staging"})
        _switch_active_generation(layout, generation)
        gen_setup_bin = generation / "setup" / "kinaiya-setup.exe"
        if os.path.lexists(gen_setup_bin):
            setup_bytes = _validate_pe_x86_64_file(gen_setup_bin, label="kinaiya-setup.exe")
            _atomic_write_owner_binary(
                gen_setup_bin, layout.install / "kinaiya-setup.exe", setup_bytes
            )
        gen_launcher_bin = generation / "desktop" / "kinaiya-desktop.exe"
        if os.path.lexists(gen_launcher_bin):
            launcher_bytes = _validate_pe_x86_64_file(gen_launcher_bin, label="kinaiya-desktop.exe")
            _atomic_write_owner_binary(
                gen_launcher_bin, layout.bin / "kinaiya-desktop.exe", launcher_bytes
            )
        result = {
            "action": "code_rollback",
            "generation": name,
            "database_restored": False,
            "services_restarted": False,
            "tasks_replayed": False,
        }
        atomic_json(layout.install / "recovery.json", result)
        pending.unlink()
        return result


def _cleanup_shell_integration(layout: Layout) -> None:
    if not IS_WINDOWS:
        return
    marker = layout.install / "shell-integration.json"
    if not os.path.lexists(marker):
        return
    if is_reparse_point(marker) or not marker.is_file():
        raise InstallError("Shell integration marker is an unsafe alias")
    data = read_json(marker)
    if isinstance(data, dict):
        shortcuts = data.get("shortcuts")
        if isinstance(shortcuts, list):
            for raw_path in shortcuts:
                if not isinstance(raw_path, str) or not raw_path.strip():
                    continue
                lnk = Path(raw_path)
                if (
                    lnk.is_absolute()
                    and lnk.suffix.lower() == ".lnk"
                    and not is_reparse_point(lnk)
                    and lnk.is_file()
                ):
                    lnk.unlink(missing_ok=True)
        if data.get("uninstall_registry_key") or data.get("registry_key"):
            import winreg

            try:
                winreg.DeleteKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Kinaiya",
                )
            except FileNotFoundError:
                pass
    marker.unlink(missing_ok=True)


def _path_within_dir(candidate: Path | str, root: Path) -> bool:
    try:
        cand_norm = Path(os.path.normcase(os.path.abspath(candidate)))
        root_norm = Path(os.path.normcase(os.path.abspath(root)))
        return cand_norm == root_norm or cand_norm.is_relative_to(root_norm)
    except (OSError, ValueError):
        return False


def _running_inside_dir(root: Path) -> bool:
    for probe in (sys.executable, sys.prefix):
        if probe and _path_within_dir(probe, root):
            return True
    try:
        if _path_within_dir(Path.cwd(), root):
            return True
    except OSError:
        pass
    return False


def _clear_stale_uninstall_finalize(layout: Layout) -> None:
    finalize_marker = layout.install / UNINSTALL_FINALIZE_FILENAME
    if os.path.lexists(finalize_marker) and not is_reparse_point(finalize_marker):
        finalize_marker.unlink(missing_ok=True)


def _windows_uninstall_cleanup(layout: Layout, *, unlink_current_pointer: bool = True) -> None:
    _cleanup_shell_integration(layout)
    setup_bin = layout.install / "kinaiya-setup.exe"
    if os.path.lexists(setup_bin) and not is_reparse_point(setup_bin):
        try:
            setup_bin.unlink(missing_ok=True)
        except PermissionError:
            if not _is_parent_setup_binary(setup_bin):
                raise
            parked = setup_bin.with_name(f".kinaiya-uninstall-{uuid.uuid4().hex}.tmp")
            os.replace(setup_bin, parked)
            try:
                parked.unlink(missing_ok=True)
            except OSError:
                pass
    desktop_bin = layout.bin / "kinaiya-desktop.exe"
    if os.path.lexists(desktop_bin) and not is_reparse_point(desktop_bin):
        desktop_bin.unlink(missing_ok=True)
    _sweep_stale_exe_temps(layout.install)
    _sweep_stale_exe_temps(layout.bin)
    if unlink_current_pointer:
        (layout.install / CURRENT_POINTER_FILENAME).unlink(missing_ok=True)


def uninstall(layout, *, delete_data=False, confirmation=None, busy=ports_busy):
    verify_layout(layout)
    if delete_data and confirmation != "DELETE":
        raise InstallError("Data deletion requires a separate --confirm-data-deletion DELETE")
    with operation_lock(layout.install / "runtime.lock"):
        verify_layout(layout)
        if _is_mutation_busy(layout, busy):
            raise InstallError("Services are busy; stop them explicitly before uninstall")
        if (layout.install / "pending.json").exists():
            raise InstallError("Resolve interrupted operation before uninstall")
        current_receipt(layout)
        wrapper = layout.bin / ("kinaiya.cmd" if IS_WINDOWS else "kinaiya")
        if is_reparse_point(wrapper) or (
            wrapper.exists() and wrapper.read_bytes() != launcher_text(layout).encode("utf-8")
        ):
            raise InstallError("Preserving unrelated or modified launcher")
        generations = layout.install / "generations"
        finalize_marker = layout.install / UNINSTALL_FINALIZE_FILENAME
        self_in_generations = (
            IS_WINDOWS and generations.exists() and _running_inside_dir(generations)
        )
        if self_in_generations:
            invoked_cmd = os.environ.get("KINAIYA_CMD", "")
            invoked_gen = os.environ.get("KINAIYA_GEN", "")
            active_gen = active_generation_dir(layout)
            via_launcher = bool(
                invoked_cmd
                and invoked_gen
                and active_gen is not None
                and _same_path(invoked_cmd, wrapper)
                and _same_path(invoked_gen, active_gen)
            )
            if not via_launcher:
                raise InstallError(
                    "Cannot uninstall from inside the active generation runtime directly; "
                    "run kinaiya.cmd uninstall or kinaiya-setup.exe --uninstall"
                )
            os.chdir(layout.install)
            for entry in list(generations.iterdir()):
                if _same_path(entry, active_gen):
                    continue
                if is_reparse_point(entry):
                    raise InstallError(f"Refusing to remove reparse point in generations: {entry}")
                if entry.is_dir():
                    shutil.rmtree(entry)
                else:
                    entry.unlink(missing_ok=True)
            _windows_uninstall_cleanup(layout)
            if delete_data:
                for directory in (layout.data, layout.cache):
                    if directory.exists():
                        shutil.rmtree(directory)
                layout.config.unlink(missing_ok=True)
                (layout.config.parent / "install-root.json").unlink(missing_ok=True)
            result = {
                "action": "uninstalled",
                "data_deleted": delete_data,
                "workspace_deleted": False,
            }
            atomic_json(layout.install / "recovery.json", result)
            atomic_json(
                finalize_marker,
                {"schema_version": 1, "generation": active_gen.name},
            )
            return result
        if generations.exists():
            shutil.rmtree(generations)
        if IS_WINDOWS:
            _windows_uninstall_cleanup(layout)
        else:
            current = layout.install / "current"
            if os.path.lexists(current):
                remove_link(current)
        wrapper.unlink(missing_ok=True)
        _clear_stale_uninstall_finalize(layout)
        if delete_data:
            for directory in (layout.data, layout.cache):
                if directory.exists():
                    shutil.rmtree(directory)
            layout.config.unlink(missing_ok=True)
            (layout.config.parent / "install-root.json").unlink(missing_ok=True)
        result = {"action": "uninstalled", "data_deleted": delete_data, "workspace_deleted": False}
        # Keep the marker and same lock inode so competing installers cannot bypass
        # serialization by recreating a removed lock while it is still held.
        atomic_json(layout.install / "recovery.json", result)
        return result

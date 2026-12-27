"""Build immutable release assets from Git objects, never the developer worktree.

Run from the repository root: ``python -m scripts.build_release --help``.
No credentials or network access are needed by the bundler.
"""

import argparse
import gzip
import hashlib
import io
import json
import re
import struct
import subprocess
import tarfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import Any, cast

from packages.distribution.releases import (
    ROOT,
    ReleaseError,
    release_tag,
    validate_identity,
    validate_manifest,
    verify_artifact,
    verify_gzip_archive,
)

EXPLICIT_SOURCE_FILES = {
    "pyproject.toml",
    "requirements-runtime.lock",
    "LICENSE",
    "README.md",
    "install.sh",
    "install.ps1",
    "packages/agent_adapters/pi_peer.mjs",
}
SOURCE_ROOTS = {"core", "services", "packages", "harnesses"}
SOURCE_SUFFIXES = {".py", ".json", ".txt", ".patch"}
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 512 * 1024 * 1024
MAX_FILES = 10000


def validate_archive_name(name):
    """Only portable relative archive paths, never traversal or Windows aliases."""
    parts = name.split("/")
    if len(name) > 240 or any(
        part in ("", ".", "..")
        or len(part) > 100
        or not re.fullmatch(r"[a-zA-Z0-9_@+.-]+", part)
        or part.endswith((".", " "))
        or part.split(".")[0].upper()
        in {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *[f"COM{i}" for i in range(1, 10)],
            *[f"LPT{i}" for i in range(1, 10)],
        }
        for part in parts
    ):
        raise ReleaseError("Unsafe archive member name")
    return name


def _check_files(files):
    if (
        len(files) > MAX_FILES
        or sum(len(content) for content, _ in files.values()) > MAX_TOTAL_BYTES
    ):
        raise ReleaseError("Archive resource bound exceeded")
    folded = set()
    for name, (content, _) in files.items():
        validate_archive_name(name)
        if name.casefold() in folded:
            raise ReleaseError("Archive member case collision")
        folded.add(name.casefold())
        if len(content) > MAX_FILE_BYTES:
            raise ReleaseError("Archive file size bound exceeded")


def _source_allowed(name):
    parts = PurePosixPath(name).parts
    if name in EXPLICIT_SOURCE_FILES:
        return True
    if any(part.startswith(".") or part == "__pycache__" for part in parts):
        return False
    if PurePosixPath(name).suffix != ".py" and (
        PurePosixPath(name).name.casefold() == "config.json"
        or re.match(r"(?:credentials?|secrets?|tokens?)(?:[._-]|$)", PurePosixPath(name).name, re.I)
    ):
        return False
    return (
        parts[0] in SOURCE_ROOTS
        or name.startswith("evaluation/harness/")
        or name == "evaluation/__init__.py"
    ) and PurePosixPath(name).suffix in SOURCE_SUFFIXES


def _json(data):
    return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def _archive(path, files):
    _check_files(files)
    with path.open("xb") as raw:
        with gzip.GzipFile(fileobj=raw, filename="", mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
                for name, (content, mode) in sorted(files.items()):
                    info = tarfile.TarInfo(name)
                    info.size = len(content)
                    info.mode = mode
                    archive.addfile(info, io.BytesIO(content))


def _validate_pe_x86_64_bytes(raw: bytes, *, label: str = "Windows setup executable") -> bytes:
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ReleaseError(f"{label} size bound exceeded")
    if len(raw) < 0x40 or raw[:2] != b"MZ":
        raise ReleaseError(f"{label} must be a valid x86_64 PE binary")
    e_lfanew = struct.unpack_from("<I", raw, 0x3C)[0]
    if e_lfanew < 0x40 or e_lfanew + 24 > len(raw):
        raise ReleaseError(f"{label} has invalid PE header offset")
    if raw[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise ReleaseError(f"{label} lacks PE signature")
    machine = struct.unpack_from("<H", raw, e_lfanew + 4)[0]
    if machine != 0x8664:
        raise ReleaseError(f"{label} must target x86_64 (AMD64)")
    return raw


def _validate_pe_x86_64(path: Path) -> bytes:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ReleaseError("Invalid Windows setup executable")
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE_BYTES + 1)
    return _validate_pe_x86_64_bytes(raw, label="Windows setup executable")


def _read_and_validate_desktop_zip(
    path: Path,
    *,
    require_identity: dict[str, Any] | None = None,
    match_identity_if_present: dict[str, Any] | None = None,
) -> dict[str, bytes]:
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ReleaseError("Invalid Windows desktop ZIP archive")
    zip_size = path.stat().st_size
    if zip_size <= 0 or zip_size > MAX_TOTAL_BYTES:
        raise ReleaseError("Windows desktop ZIP size bound exceeded")

    files: dict[str, bytes] = {}
    seen_folded: set[str] = set()
    total_bytes = 0
    try:
        with path.open("rb") as raw_stream, zipfile.ZipFile(raw_stream, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILES:
                raise ReleaseError("Desktop ZIP entry count bound exceeded")
            for info in infos:
                if info.flag_bits & 0x1:
                    raise ReleaseError("Encrypted desktop ZIP entries are not permitted")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ReleaseError("Unsupported desktop ZIP compression method")
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise ReleaseError("Desktop ZIP symlink is not permitted")
                if unix_mode not in (0, 0o100000, 0o040000):
                    raise ReleaseError("Unsupported desktop ZIP member type")

                # Verify local file header consistency against central directory.
                raw_stream.seek(info.header_offset)
                lhdr = raw_stream.read(30)
                if len(lhdr) != 30:
                    raise ReleaseError("Truncated desktop ZIP local header")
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
                    raise ReleaseError("Invalid desktop ZIP local header signature")
                if l_flags != info.flag_bits or l_method != info.compress_type:
                    raise ReleaseError("Desktop ZIP local/central metadata mismatch")
                if (info.flag_bits & 0x08) == 0 and (
                    l_crc != info.CRC or l_comp != info.compress_size or l_uncomp != info.file_size
                ):
                    raise ReleaseError("Desktop ZIP local/central size or CRC mismatch")
                raw_name_bytes = raw_stream.read(l_nlen)
                if (
                    len(raw_name_bytes) != l_nlen
                    or b"\\" in raw_name_bytes
                    or b"\x00" in raw_name_bytes
                ):
                    raise ReleaseError("Unsafe desktop ZIP local header filename")

                if info.is_dir():
                    if info.file_size != 0 or unix_mode == 0o100000:
                        raise ReleaseError("Invalid desktop ZIP directory entry")
                    stripped = info.filename.rstrip("/")
                    if stripped:
                        validate_archive_name(stripped)
                        if any(part.startswith(".") for part in stripped.split("/")):
                            raise ReleaseError("Hidden desktop ZIP directory is not permitted")
                    continue

                name = validate_archive_name(info.filename)
                if any(part.startswith(".") for part in name.split("/")):
                    raise ReleaseError("Hidden desktop ZIP file is not permitted")
                folded = name.casefold()
                if folded in seen_folded:
                    raise ReleaseError("Desktop ZIP member case collision")
                seen_folded.add(folded)
                if info.file_size < 0 or info.file_size > MAX_FILE_BYTES:
                    raise ReleaseError("Desktop ZIP file size bound exceeded")

                chunks: list[bytes] = []
                member_len = 0
                with zf.open(info, "r") as member_stream:
                    while True:
                        chunk = member_stream.read(
                            min(1024 * 1024, MAX_FILE_BYTES - member_len + 1)
                        )
                        if not chunk:
                            break
                        member_len += len(chunk)
                        total_bytes += len(chunk)
                        if member_len > MAX_FILE_BYTES or total_bytes > MAX_TOTAL_BYTES:
                            raise ReleaseError("Desktop ZIP decompression bound exceeded")
                        chunks.append(chunk)
                content = b"".join(chunks)
                if len(content) != info.file_size or (zlib.crc32(content) & 0xFFFFFFFF) != info.CRC:
                    raise ReleaseError("Desktop ZIP member size or CRC-32 mismatch")
                if len(files) >= MAX_FILES:
                    raise ReleaseError("Desktop ZIP file count bound exceeded")
                files[name] = content
    except ReleaseError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, zlib.error) as exc:
        raise ReleaseError("Invalid Windows desktop ZIP archive") from exc

    required = {
        "kinaiya_flutter.exe",
        "kinaiya-desktop.exe",
        "flutter_windows.dll",
        "data/icudtl.dat",
        "data/app.so",
    }
    if not required <= files.keys() or not any(
        name.startswith("data/flutter_assets/") for name in files
    ):
        raise ReleaseError("Desktop ZIP missing required Flutter Windows runtime files")
    _validate_pe_x86_64_bytes(files["kinaiya-desktop.exe"], label="kinaiya-desktop.exe")

    if "release-identity.json" in files:
        try:
            desk_identity = json.loads(files["release-identity.json"].decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise ReleaseError("Invalid desktop release-identity.json") from exc
        expected = require_identity or match_identity_if_present
        if expected is not None and (
            not isinstance(desk_identity, dict)
            or any(desk_identity.get(k) != v for k, v in expected.items() if k != "artifacts")
        ):
            raise ReleaseError("Desktop/manifest identity mismatch")
    elif require_identity is not None:
        raise ReleaseError("Desktop ZIP missing required release-identity.json")

    return files


def _write_deterministic_zip(dest_path: Path, files: dict[str, bytes]) -> None:
    with dest_path.open("xb") as raw:
        with zipfile.ZipFile(raw, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, content in sorted(files.items()):
                zi = zipfile.ZipInfo(filename=name, date_time=(1980, 1, 1, 0, 0, 0))
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.create_system = 3
                mode = 0o755 if name.endswith((".exe", ".dll")) else 0o644
                zi.external_attr = (0o100000 | mode) << 16
                zf.writestr(zi, content, compress_type=zipfile.ZIP_DEFLATED)


def build_release(
    repo,
    output,
    *,
    channel,
    version,
    build_number,
    source_sha,
    web_dir=None,
    web_source_sha=None,
    windows_setup_exe=None,
    windows_desktop_zip=None,
    windows_source_sha=None,
):
    """Return and write a v1 manifest plus reproducible source, web, and Windows desktop assets."""
    repo, output = Path(repo), Path(output)
    if output.exists():
        raise ReleaseError("Output already exists; immutable assets are never overwritten")
    if web_dir is not None and web_source_sha != source_sha:
        raise ReleaseError("Prebuilt web/source identity mismatch")
    if windows_source_sha is not None and windows_source_sha != source_sha:
        raise ReleaseError("Prebuilt Windows/source identity mismatch")
    identity = {
        "schema_version": 1,
        "channel": channel,
        "version": version
        if channel == "stable"
        else f"{version}-nightly.{build_number}+{source_sha[:12]}",
        "build_number": build_number,
        "source_sha": source_sha,
        "protocol_min": 1,
        "protocol_max": 1,
        "state_schema": 1,
        "min_updater": 1,
    }
    tag = release_tag(validate_identity(identity))
    if _git(repo, "cat-file", "-t", source_sha).strip() != b"commit":
        raise ReleaseError("source_sha must identify a commit")
    files = {}
    for entry in _git(repo, "ls-tree", "-rz", "--full-tree", source_sha).split(b"\0"):
        if not entry:
            continue
        meta, raw_name = entry.split(b"\t", 1)
        mode, _, oid = meta.split()
        name = raw_name.decode("utf-8")
        if not _source_allowed(name):
            continue
        if mode not in (b"100644", b"100755"):
            raise ReleaseError("Source symlink/submodule is not permitted")
        validate_archive_name(name)
        size = int(_git(repo, "cat-file", "-s", oid.decode()))
        if (
            size > MAX_FILE_BYTES
            or len(files) >= MAX_FILES
            or sum(len(c) for c, _ in files.values()) + size > MAX_TOTAL_BYTES
        ):
            raise ReleaseError("Source resource bound exceeded")
        files[name] = (
            _git(repo, "cat-file", "blob", oid.decode()),
            0o755 if mode == b"100755" else 0o644,
        )
    if "requirements-runtime.lock" not in files:
        raise ReleaseError("Missing committed runtime lock")
    web_files = {}
    if web_dir is not None:
        web_dir = Path(web_dir)
        if web_dir.is_symlink() or not web_dir.is_dir():
            raise ReleaseError("Invalid web build directory")
        for path in sorted(web_dir.rglob("*")):
            if path.is_symlink():
                raise ReleaseError("Web symlink is not permitted")
            if path.is_dir():
                continue
            name = validate_archive_name(path.relative_to(web_dir).as_posix())
            # Flutter's build system writes a local cache marker into outputDir.
            # It is neither a served asset nor deterministic release input.
            if name == ".last_build_id":
                continue
            if any(p.startswith(".") for p in name.split("/")):
                raise ReleaseError("Hidden web build file is not permitted")
            if path.stat().st_size > MAX_FILE_BYTES or len(web_files) >= MAX_FILES:
                raise ReleaseError("Web resource bound exceeded")
            web_files[name] = (path.read_bytes(), 0o644)
            _check_files(web_files)
        if not {"index.html", "main.dart.js"} <= web_files.keys():
            raise ReleaseError("Missing required compiled web files")
        files.update(
            {f"apps/kinaiya_flutter/build/web/{name}": value for name, value in web_files.items()}
        )
        web_files["release-identity.json"] = (_json(identity), 0o644)
    _check_files(files)
    inventory = {
        "source_sha": source_sha,
        "runtime_lock": {
            "name": "requirements-runtime.lock",
            "sha256": hashlib.sha256(files["requirements-runtime.lock"][0]).hexdigest(),
        },
        "files": [
            {"name": name, "sha256": hashlib.sha256(content).hexdigest(), "mode": mode}
            for name, (content, mode) in sorted(files.items())
        ],
    }
    files["release-inventory.json"] = (_json(inventory), 0o644)
    files["release-identity.json"] = (_json(identity), 0o644)
    setup_bytes = _validate_pe_x86_64(windows_setup_exe) if windows_setup_exe is not None else None
    desktop_files = (
        _read_and_validate_desktop_zip(windows_desktop_zip, match_identity_if_present=identity)
        if windows_desktop_zip is not None
        else None
    )
    if desktop_files is not None:
        desktop_files["release-identity.json"] = _json(identity)

    output.mkdir(parents=True, exist_ok=False)
    name = f"kinaiya-{tag}-source.tar.gz"
    path = output / name
    _archive(path, files)
    data = {
        **identity,
        "artifacts": [
            {
                "name": name,
                "platform": "linux",
                "architecture": "any",
                "role": "source",
                "url": f"{ROOT}/download/{tag}/{name}",
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size": path.stat().st_size,
            }
        ],
    }
    if web_files:
        web_name = f"kinaiya-{tag}-web.tar.gz"
        web_path = output / web_name
        _archive(web_path, web_files)
        data["artifacts"].append(
            {
                "name": web_name,
                "platform": "web",
                "architecture": "any",
                "role": "web",
                "url": f"{ROOT}/download/{tag}/{web_name}",
                "sha256": hashlib.sha256(web_path.read_bytes()).hexdigest(),
                "size": web_path.stat().st_size,
            }
        )
    if setup_bytes is not None:
        setup_name = f"kinaiya-{tag}-windows-x86_64-setup.exe"
        setup_path = output / setup_name
        with setup_path.open("xb") as setup_out:
            setup_out.write(setup_bytes)
        data["artifacts"].append(
            {
                "name": setup_name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "setup",
                "url": f"{ROOT}/download/{tag}/{setup_name}",
                "sha256": hashlib.sha256(setup_bytes).hexdigest(),
                "size": len(setup_bytes),
            }
        )
    if desktop_files is not None:
        desktop_name = f"kinaiya-{tag}-windows-x86_64-desktop.zip"
        desktop_path = output / desktop_name
        _write_deterministic_zip(desktop_path, desktop_files)
        desktop_raw = desktop_path.read_bytes()
        data["artifacts"].append(
            {
                "name": desktop_name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "desktop",
                "url": f"{ROOT}/download/{tag}/{desktop_name}",
                "sha256": hashlib.sha256(desktop_raw).hexdigest(),
                "size": len(desktop_raw),
            }
        )
    validate_manifest(data)
    (output / "release-manifest.json").write_bytes(_json(data))
    return data


class _ReleaseTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        # TarInfo normally consumes PAX/GNU metadata before yielding members.
        # Reject it here, before an attacker-controlled size reaches that parser.
        if self.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
            raise ReleaseError("Release archive must contain only regular USTAR files")
        # The stdlib's private extension-dispatch hook has no typeshed stub.
        return cast(Any, tarfile.TarInfo)._proc_member(self, archive)


def validate_bundle(directory):
    """Verify digests and stream bounded regular-file archives without extracting."""
    directory = Path(directory)
    manifest_path = directory / "release-manifest.json"
    if manifest_path.is_symlink() or manifest_path.stat().st_size > 1024 * 1024:
        raise ReleaseError("Invalid local manifest size/type")
    data = validate_manifest(json.loads(manifest_path.read_bytes()))
    for artifact in data["artifacts"]:
        path = directory / artifact["name"]
        verify_artifact(path, artifact)
        if artifact["platform"] not in ("linux", "windows", "web"):
            continue
        if artifact["platform"] == "windows":
            role = artifact.get("role")
            if role == "setup" or artifact["name"].endswith("-setup.exe"):
                _validate_pe_x86_64(path)
                continue
            if role == "desktop" or artifact["name"].endswith("-desktop.zip"):
                _read_and_validate_desktop_zip(path, require_identity=data)
                continue
            if not artifact["name"].endswith(".tar.gz"):
                continue
        verify_gzip_archive(path, MAX_TOTAL_BYTES + MAX_FILES * 1024 + 10240)
        seen, total, archive_identity = set(), 0, None
        try:
            with tarfile.open(path, "r|gz", tarinfo=_ReleaseTarInfo) as archive:
                for member in archive:
                    validate_archive_name(member.name)
                    folded = member.name.casefold()
                    if (
                        not member.isfile()
                        or member.issparse()
                        or folded in seen
                        or member.size > MAX_FILE_BYTES
                        or member.size < 0
                    ):
                        raise ReleaseError("Unsafe archive member type, duplicate or size")
                    seen.add(folded)
                    total += member.size
                    if len(seen) > MAX_FILES or total > MAX_TOTAL_BYTES:
                        raise ReleaseError("Archive resource bound exceeded")
                    if member.name == "release-identity.json":
                        archive_identity = json.load(archive.extractfile(member))
        except (tarfile.TarError, OSError, ValueError) as exc:
            raise ReleaseError("Invalid release archive") from exc
        required = (
            {"release-identity.json", "index.html", "main.dart.js"}
            if artifact["platform"] == "web"
            else {
                "release-identity.json",
                "release-inventory.json",
                "pyproject.toml",
                "requirements-runtime.lock",
                "license",
            }
        )
        if not required <= seen:
            raise ReleaseError("Archive missing required release files")
        if not isinstance(archive_identity, dict) or any(
            archive_identity.get(key) != value for key, value in data.items() if key != "artifacts"
        ):
            raise ReleaseError("Archive/manifest identity mismatch")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--validate", type=Path, help="Validate an existing bundle without network access"
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path)
    parser.add_argument("--channel", choices=("stable", "nightly"), default="nightly")
    parser.add_argument("--version", help="Base X.Y.Z; never an alpha/prerelease tag")
    parser.add_argument("--build-number", type=int)
    parser.add_argument("--source-sha")
    parser.add_argument("--web-dir", type=Path)
    parser.add_argument("--web-source-sha")
    parser.add_argument("--windows-setup-exe", type=Path)
    parser.add_argument("--windows-desktop-zip", type=Path)
    parser.add_argument("--windows-source-sha")
    args = parser.parse_args()
    try:
        if args.validate:
            data = validate_bundle(args.validate)
            print(f"validated {release_tag(data)}")
        else:
            if any(
                value is None
                for value in (args.output, args.version, args.build_number, args.source_sha)
            ):
                parser.error("build requires --output, --version, --build-number and --source-sha")
            data = build_release(
                args.repo,
                args.output,
                channel=args.channel,
                version=args.version,
                build_number=args.build_number,
                source_sha=args.source_sha,
                web_dir=args.web_dir,
                web_source_sha=args.web_source_sha,
                windows_setup_exe=args.windows_setup_exe,
                windows_desktop_zip=args.windows_desktop_zip,
                windows_source_sha=args.windows_source_sha,
            )
            print(f"built {release_tag(data)} at {args.output}")
    except (ReleaseError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        parser.exit(1, f"release refused: {exc}\n")


if __name__ == "__main__":
    main()

"""Exercise the real Windows 11 installer lifecycle on the current host.

Run from a clean source checkout on a disposable native Windows 11 host or CI runner:

    python -m scripts.qualify_windows_install --root "$env:RUNNER_TEMP\\kinaiya-qualify" `
        --evidence "$env:RUNNER_TEMP\\windows-install-evidence.json"

The script builds *local, unqualified* nightly fixtures from the exact checked-out
commit, then uses the production installer functions and the installed launcher.
It never publishes a release, contacts a model provider, starts an Agent task,
requests Administrator elevation, or weakens sandbox preflight. Runtime preparation
downloads locked wheels from PyPI exactly as a real installation does.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

REPO = Path(__file__).resolve().parents[1]
TEST_PORTS = {"session": 18760, "agent": 18761}


class QualificationError(AssertionError):
    """A required lifecycle observation did not hold."""


def _require(condition, message):
    if not condition:
        raise QualificationError(message)


def _git_head():
    return subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()


def _run(argv, *, env=None, input_text=None, timeout=120, check=True):
    result = subprocess.run(
        argv, input=input_text, capture_output=True, text=True, timeout=timeout, env=env
    )
    if check and result.returncode:
        raise QualificationError(
            f"{Path(argv[0]).name} exited {result.returncode}: {result.stderr[-1500:]}"
        )
    return result


def _parse_json_output(stdout: str, label: str) -> dict:
    raw = (stdout or "").strip()
    if not raw:
        raise QualificationError(f"{label} produced empty output; expected JSON")
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    for line in reversed(raw.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    raise QualificationError(f"{label} did not emit valid JSON: {raw[-400:]}")


def _resolve_setup_exe(args, root: Path) -> Path | None:
    if args.setup_exe is not None:
        candidate = args.setup_exe
        if candidate.is_symlink() or not candidate.is_file():
            raise QualificationError(f"--setup-exe does not exist or is a symlink: {candidate}")
        return candidate.resolve()
    env_val = os.environ.get("KINAIYA_SETUP_EXE", "").strip()
    if env_val:
        candidate = Path(env_val)
        if candidate.is_symlink() or not candidate.is_file():
            raise QualificationError(
                f"KINAIYA_SETUP_EXE does not exist or is a symlink: {candidate}"
            )
        return candidate.resolve()
    if args.build_setup:
        cmake_src = REPO / "native" / "windows"
        if not (cmake_src / "CMakeLists.txt").is_file():
            raise QualificationError(
                "native/windows/CMakeLists.txt not found; cannot --build-setup"
            )
        build_dir = root / "native-setup-build"
        _run(["cmake", "-S", str(cmake_src), "-B", str(build_dir)], timeout=180)
        _run(["cmake", "--build", str(build_dir), "--config", "Release"], timeout=300)
        _run(
            ["ctest", "--test-dir", str(build_dir), "-C", "Release", "--output-on-failure"],
            timeout=180,
        )
        for rel in (build_dir / "Release" / "kinaiya-setup.exe", build_dir / "kinaiya-setup.exe"):
            if rel.is_file() and not rel.is_symlink():
                return rel.resolve()
        raise QualificationError(
            f"CMake build completed without kinaiya-setup.exe under {build_dir}"
        )
    for candidate in (
        REPO / "build-win-setup" / "Release" / "kinaiya-setup.exe",
        REPO / "build-win-setup" / "kinaiya-setup.exe",
        REPO / "native" / "windows" / "build" / "Release" / "kinaiya-setup.exe",
    ):
        if candidate.is_file() and not candidate.is_symlink():
            return candidate.resolve()
    if args.require_native_setup or os.environ.get("CI", "").lower() in {"1", "true"}:
        raise QualificationError(
            "kinaiya-setup.exe not found; pass --setup-exe, set KINAIYA_SETUP_EXE, or pass --build-setup"
        )
    return None


def _python_snippet(code, *, env=None, timeout=900, check=True):
    """Run installer code in a child so kills/locks are real process events."""
    child_env = dict(os.environ if env is None else env)
    child_env["PYTHONPATH"] = str(REPO)
    return _run([sys.executable, "-c", code], env=child_env, timeout=timeout, check=check)


def _file_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _launcher_version(layout):
    result = _run([str(layout.bin / "kinaiya.cmd"), "version"], timeout=60)
    return json.loads(result.stdout)


class Qualification:
    def __init__(self, root: Path, *, channel: str = "nightly", setup_exe: Path | None = None):
        from services.distribution.installation import Layout

        self.root = root
        self.channel = channel
        self.setup_exe = setup_exe
        self.layout = Layout.for_home(root / "home")
        self.native_home = root / "native-home"
        self.native_layout = Layout.for_home(self.native_home)
        self.native_env = {
            **os.environ,
            "USERPROFILE": str(self.native_home),
            "LOCALAPPDATA": str(self.native_home / "AppData" / "Local"),
            "APPDATA": str(self.native_home / "AppData" / "Roaming"),
        }
        self.sha = _git_head()
        self.checks: list[dict] = []
        self.bundles: dict[int, Path] = {}
        self.releases: dict[int, dict] = {}

    def record(self, name, outcome, **detail):
        entry = {"check": name, "outcome": outcome, **detail}
        self.checks.append(entry)
        print(json.dumps(entry), flush=True)

    # -- fixtures -----------------------------------------------------------

    def build_bundles(self, numbers=(1, 2, 3)):
        from scripts.build_release import build_release, validate_bundle

        for number in numbers:
            bundle = self.root / f"bundle-{number}"
            release = build_release(
                REPO,
                bundle,
                channel=self.channel,
                version="0.1.0",
                build_number=number,
                source_sha=self.sha,
            )
            validate_bundle(bundle)
            self.bundles[number], self.releases[number] = bundle, release
        self.record(
            "local_fixture_bundles",
            "built",
            channel=self.channel,
            builds=list(numbers),
            source_sha=self.sha,
        )

    def archive(self, number):
        from services.distribution.installation import source_artifact

        release = self.releases[number]
        return self.bundles[number] / source_artifact(release)["name"]

    def install(self, number):
        from services.distribution.installation import install_release

        return install_release(self.layout, self.releases[number], self.archive(number))

    def active_generation(self):
        from services.distribution.installation import active_generation_dir

        gen = active_generation_dir(self.layout)
        _require(gen is not None, "No active generation in current.json")
        return gen.name

    # -- checks -------------------------------------------------------------

    def install_ps1_refusals(self):
        """install.ps1 must reject WindowsApps Python stubs and protected system roots."""
        ps1 = REPO / "install.ps1"
        _require(ps1.is_file(), "install.ps1 is missing")

        stub_env = {
            **os.environ,
            "KINAIYA_PYTHON": r"C:\Users\Public\AppData\Local\Microsoft\WindowsApps\python.exe",
        }
        stub_res = _run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps1),
                "-Channel",
                "stable",
                "-Check",
            ],
            env=stub_env,
            timeout=60,
            check=False,
        )
        _require(stub_res.returncode != 0, "install.ps1 accepted a WindowsApps Python stub")
        _require("WindowsApps" in (stub_res.stderr + stub_res.stdout), stub_res.stderr)

        protected_res = _run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps1),
                "-Channel",
                "stable",
                "-Workspace",
                r"C:\Windows\kinaiya-forbidden",
                "-Check",
            ],
            timeout=60,
            check=False,
        )
        _require(protected_res.returncode != 0, "install.ps1 accepted a protected Windows root")
        self.record(
            "install_ps1_refusals",
            "refused",
            windowsapps_rejected=True,
            protected_root_rejected=True,
        )

    def preflight(self):
        from services.distribution.installation import InstallError, preflight

        try:
            result = preflight(self.layout)
        except InstallError as exc:
            self.record("preflight", "refused", message=str(exc))
            raise
        self.record("preflight", "passed", **result)

    def tampered_digest_refused(self):
        from services.distribution.installation import install_release

        tampered = self.root / "tampered.tar.gz"
        data = bytearray(self.archive(1).read_bytes())
        data[len(data) // 2] ^= 0xFF
        tampered.write_bytes(bytes(data))
        try:
            install_release(self.layout, self.releases[1], tampered)
        except Exception as exc:  # noqa: BLE001 -- any refusal is acceptable, success is not
            message = f"{type(exc).__name__}: {exc}"
        else:
            raise QualificationError("tampered archive was installed")
        _require(
            not (self.layout.install / "current.json").exists(),
            "tampered install created current.json",
        )
        _require(
            not (self.layout.install / "pending.json").exists(),
            "tampered install left pending.json",
        )
        self.record("invalid_digest", "refused", message=message[:300])

    def clean_install(self):
        self.install(1)
        _require((self.layout.install / "current.json").is_file(), "missing install/current.json")
        _require((self.layout.bin / "kinaiya.cmd").is_file(), "missing bin/kinaiya.cmd")
        version = _launcher_version(self.layout)
        _require(version["release"]["build_number"] == 1, f"unexpected version {version}")
        self.generation_1 = self.active_generation()
        gen_dir = self.layout.install / "generations" / self.generation_1
        _require(
            (gen_dir / "runtime" / "Scripts" / "python.exe").is_file(), "missing Scripts/python.exe"
        )
        _require((gen_dir / "launch.cmd").is_file(), "missing launch.cmd")
        self.record("clean_install", "passed", generation=self.generation_1, build_number=1)

    def rerun_is_current(self):
        before = self.active_generation()
        self.install(1)
        _require(self.active_generation() == before, "rerun replaced current generation")
        self.record("rerun_same_release", "current", generation=before)

    def configure(self):
        from core.platform.security import verify_owner_only

        argv = [str(self.layout.bin / "kinaiya.cmd"), "setup", "--yes", "--endpoint"]
        argv += ["http://127.0.0.1:8080/v1", "--model", "qualification-no-provider"]
        result = json.loads(_run(argv, timeout=120).stdout)
        _require(
            result["ready"] is False and result["provider_connection"] == "not_checked", result
        )
        verify_owner_only(self.layout.data / "service-tokens.json", label="service-tokens.json")
        verify_owner_only(self.layout.config, label="config.json")
        config = json.loads(self.layout.config.read_text(encoding="utf-8"))
        config["session_url"] = f"http://127.0.0.1:{TEST_PORTS['session']}"
        config["agent_url"] = f"http://127.0.0.1:{TEST_PORTS['agent']}"
        self.layout.config.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        self.config_digest = _file_digest(self.layout.config)
        self.record("agent_only_setup", "configured", provider_contacted=False, acl_verified=True)

    def interrupted_update_recovers(self):
        """Terminate child during staging; pending.json must block blind retry until recover."""
        from services.distribution.installation import InstallError, recover

        marker = self.root / "staging-started"
        code = (
            "import json, time\n"
            "from pathlib import Path\n"
            "from services.distribution.installation import Layout, install_release\n"
            f"layout = Layout.for_home(Path({str(self.root / 'home')!r}))\n"
            f"release = json.loads(Path({str(self.bundles[2] / 'release-manifest.json')!r}).read_text())\n"
            "def stalled(generation, source):\n"
            f"    Path({str(marker)!r}).write_text(generation.name)\n"
            "    time.sleep(600)\n"
            f"install_release(layout, release, Path({str(self.archive(2))!r}), prepare=stalled)\n"
        )
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        child = subprocess.Popen([sys.executable, "-c", code], env=env)
        try:
            deadline = time.monotonic() + 120
            while not marker.exists():
                _require(child.poll() is None, f"staging child exited early ({child.returncode})")
                _require(time.monotonic() < deadline, "staging did not start")
                time.sleep(0.1)
            child.kill()
        finally:
            child.wait(timeout=30)
        _require((self.layout.install / "pending.json").exists(), "no journal after interruption")
        _require(self.active_generation() == self.generation_1, "interrupted stage switched")
        try:
            self.install(2)
        except InstallError as exc:
            blocked = str(exc)
        else:
            raise QualificationError("update proceeded over an interrupted journal")
        result = recover(self.layout)
        _require(result["action"] == "discarded_stage", result)
        _require(
            not (self.layout.install / "generations" / marker.read_text()).exists(), "stage kept"
        )
        self.record(
            "interrupted_update", "recovered", blocked_retry=blocked, recovery=result["action"]
        )

    def concurrent_update_refused(self):
        from services.distribution.installation import operation_lock

        with operation_lock(self.layout.install / "runtime.lock"):
            result = _python_snippet(
                "import json\n"
                "from pathlib import Path\n"
                "from services.distribution.installation import Layout, install_release, InstallError\n"
                f"layout = Layout.for_home(Path({str(self.root / 'home')!r}))\n"
                f"release = json.loads(Path({str(self.bundles[2] / 'release-manifest.json')!r}).read_text())\n"
                "try:\n"
                f"    install_release(layout, release, Path({str(self.archive(2))!r}))\n"
                "except InstallError as exc:\n"
                "    print('REFUSED', exc)\n"
                "else:\n"
                "    raise SystemExit('concurrent update acquired the lock')\n"
            )
        _require("REFUSED" in result.stdout, result.stdout)
        self.record("concurrent_update", "refused", message=result.stdout.strip())

    def update(self):
        self.install(2)
        version = _launcher_version(self.layout)
        _require(version["release"]["build_number"] == 2, f"unexpected version {version}")
        _require(_file_digest(self.layout.config) == self.config_digest, "update changed config")
        self.generation_2 = self.active_generation()
        _require(self.generation_2 != self.generation_1, "update reused generation")
        self.record("update", "passed", generation=self.generation_2, config_preserved=True)

    def dirty_source_refused(self):
        from services.distribution.installation import InstallError, active_generation_dir

        gen = active_generation_dir(self.layout)
        _require(gen is not None, "missing active generation")
        source = gen / "source" / "README.md"
        original = source.read_bytes()
        source.write_bytes(original + b"\nlocal modification\n")
        try:
            self.install(3)
        except InstallError as exc:
            message = str(exc)
        else:
            raise QualificationError("update replaced locally modified source")
        finally:
            source.write_bytes(original)
        _require(self.active_generation() == self.generation_2, "dirty refusal switched")
        self.record("dirty_source_update", "refused", message=message)

    def older_release_refused(self):
        from services.distribution.installation import InstallError

        try:
            self.install(1)
        except InstallError as exc:
            message = str(exc)
        else:
            raise QualificationError("older release was installed as an update")
        self.record("downgrade", "refused", message=message)

    def sandbox_denials(self):
        from services.distribution.installation import active_generation_dir

        gen = active_generation_dir(self.layout)
        _require(gen is not None, "missing active generation")
        python = gen / "runtime" / "Scripts" / "python.exe"
        source = gen / "source"
        env = {**os.environ, "PYTHONPATH": str(source)}
        probe = _run(
            [str(python), "-m", "core.platform.win32_sandbox", "--preflight-probe"],
            env=env,
            timeout=60,
        )
        self.record("sandbox_denials", "denied", preflight_probe_stdout=probe.stdout.strip())

    def services(self):
        from core.platform.process import popen_creation_flags, terminate_process_tree
        from services.distribution.installation import InstallError, operation_lock

        for port in TEST_PORTS.values():
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
        processes, logs, observed = [], [], {}
        try:
            for service, port in TEST_PORTS.items():
                log = (self.root / f"{service}.log").open("wb")
                logs.append(log)
                process = subprocess.Popen(
                    [str(self.layout.bin / "kinaiya.cmd"), "serve", service, "--port", str(port)],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=popen_creation_flags(new_group=True),
                )
                processes.append(process)
                for _ in range(300):
                    _require(process.poll() is None, f"{service} exited during startup")
                    try:
                        with urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as response:
                            health = json.load(response)
                        break
                    except (OSError, HTTPError, ValueError):
                        time.sleep(0.1)
                else:
                    raise QualificationError(f"{service} health deadline exceeded")
                _require(
                    health.get("service") == service and health.get("status") == "ready", health
                )
                observed[service] = "ready"
            try:
                urlopen(f"http://127.0.0.1:{TEST_PORTS['session']}/v1/sessions", timeout=3)
            except HTTPError as exc:
                _require(exc.code in (401, 403), f"unexpected unauthenticated status {exc.code}")
                observed["unauthenticated_owner_read"] = exc.code
            else:
                raise QualificationError("unauthenticated owner read was allowed")
            try:
                with operation_lock(self.layout.install / "runtime.lock"):
                    raise QualificationError("updater lock acquired while services run")
            except InstallError:
                observed["update_lock"] = "blocked_while_serving"
        finally:
            for process in reversed(processes):
                terminate_process_tree(process)
            for log in logs:
                log.close()
        self.record("services", "passed", **observed, provider_contacted=False, tasks_started=0)

    def _cli(self, *args):
        out = _run([str(self.layout.bin / "kinaiya.cmd"), *args], timeout=120).stdout
        start = out.find("{")
        _require(start >= 0, f"no JSON result from kinaiya {args[0]}")
        return json.loads(out[start:])

    def rollback(self):
        result = self._cli("rollback", "--generation", self.generation_1, "--yes")
        _require(_launcher_version(self.layout)["release"]["build_number"] == 1, "rollback failed")
        _require(result["database_restored"] is False, result)
        result_forward = self._cli("rollback", "--generation", self.generation_2, "--yes")
        _require(
            _launcher_version(self.layout)["release"]["build_number"] == 2, "roll forward failed"
        )
        self.record(
            "compatible_rollback",
            "passed",
            to=self.generation_1,
            back_to=self.generation_2,
            action=result_forward["action"],
            database_restored=False,
        )

    def uninstall(self):
        result = self._cli("uninstall", "--yes")
        _require(
            not (self.layout.bin / "kinaiya.cmd").exists(),
            "launcher remained after uninstall",
        )
        _require(
            not (self.layout.install / "current.json").exists(),
            "current.json remained after uninstall",
        )
        _require(self.layout.config.is_file() and self.layout.data.is_dir(), "user data removed")
        _require(_file_digest(self.layout.config) == self.config_digest, "config changed")
        self.record("uninstall", "passed", data_retained=True, **result)

    # -- native kinaiya-setup.exe checks ------------------------------------

    def _native_setup_common_args(self):
        return [
            str(self.setup_exe),
            "--channel",
            self.channel,
            "--install-dir",
            str(self.native_layout.install),
            "--data-dir",
            str(self.native_layout.data),
            "--workspace",
            str(self.native_layout.workspace),
            "--python",
            sys.executable,
            "--no-shell-integration",
            "--json",
        ]

    def _native_layout_dict(self):
        return {
            "install": str(self.native_layout.install),
            "data": str(self.native_layout.data),
            "config": str(self.native_layout.config),
            "workspace": str(self.native_layout.workspace),
            "cache": str(self.native_layout.cache),
            "bin": str(self.native_layout.bin),
        }

    def native_setup_preflight(self):
        if self.setup_exe is None:
            self.record(
                "native_setup_preflight",
                "skipped",
                reason="kinaiya-setup.exe not provided (pass --setup-exe, set KINAIYA_SETUP_EXE, or pass --build-setup)",
            )
            return

        check_res = _run(
            [*self._native_setup_common_args(), "--bundle", str(self.bundles[1]), "--check"],
            env=self.native_env,
            timeout=120,
        )
        check_json = _parse_json_output(check_res.stdout, "kinaiya-setup.exe --check")
        _require(check_json.get("ok") is True, f"kinaiya-setup --check failed: {check_json}")

        plan_res = _run(
            [*self._native_setup_common_args(), "--bundle", str(self.bundles[1]), "--plan"],
            env=self.native_env,
            timeout=120,
        )
        plan_json = _parse_json_output(plan_res.stdout, "kinaiya-setup.exe --plan")
        _require(plan_json.get("ok") is True, f"kinaiya-setup --plan failed: {plan_json}")
        _require(
            not (self.native_layout.install / "current.json").exists(),
            "kinaiya-setup --plan created current.json",
        )
        _require(
            not (self.native_layout.install / "generations").exists(),
            "kinaiya-setup --plan created generations directory",
        )

        bad_ws = _run(
            [
                str(self.setup_exe),
                "--bundle",
                str(self.bundles[1]),
                "--channel",
                self.channel,
                "--workspace",
                r"C:\Windows\kinaiya-forbidden",
                "--check",
                "--no-shell-integration",
                "--json",
            ],
            env=self.native_env,
            timeout=60,
            check=False,
        )
        _require(bad_ws.returncode != 0, "kinaiya-setup.exe accepted a protected Windows root")

        bad_py = _run(
            [
                str(self.setup_exe),
                "--bundle",
                str(self.bundles[1]),
                "--channel",
                self.channel,
                "--python",
                r"C:\Users\Public\AppData\Local\Microsoft\WindowsApps\python.exe",
                "--check",
                "--no-shell-integration",
                "--json",
            ],
            env=self.native_env,
            timeout=60,
            check=False,
        )
        _require(bad_py.returncode != 0, "kinaiya-setup.exe accepted a WindowsApps Python stub")

        self.record(
            "native_setup_preflight",
            "passed",
            setup_exe=str(self.setup_exe),
            protected_root_rejected=True,
            windowsapps_rejected=True,
        )

    def native_setup_offline_install(self):
        if self.setup_exe is None:
            return
        from core.platform.security import verify_owner_only
        from services.distribution.installation import active_generation_dir

        install_res = _run(
            [
                *self._native_setup_common_args(),
                "--bundle",
                str(self.bundles[1]),
                "--yes",
                "--no-wizard",
            ],
            env=self.native_env,
            timeout=900,
        )
        install_json = _parse_json_output(install_res.stdout, "kinaiya-setup.exe --bundle --yes")
        _require(install_json.get("ok") is True, f"kinaiya-setup install failed: {install_json}")
        _require(
            (self.native_layout.install / "current.json").is_file(),
            "kinaiya-setup did not write current.json",
        )
        _require(
            (self.native_layout.bin / "kinaiya.cmd").is_file(),
            "kinaiya-setup did not write bin/kinaiya.cmd",
        )
        verify_owner_only(self.native_layout.install / "current.json", label="native current.json")
        verify_owner_only(self.native_layout.install / "layout.json", label="native layout.json")

        gen_dir = active_generation_dir(self.native_layout)
        _require(gen_dir is not None, "kinaiya-setup did not activate a generation")
        _require(
            (gen_dir / "runtime" / "Scripts" / "python.exe").is_file(),
            "kinaiya-setup missing runtime/Scripts/python.exe",
        )
        _require(
            (gen_dir / "source" / "services" / "distribution" / "setup_bridge.py").is_file(),
            "kinaiya-setup staged generation missing setup_bridge.py",
        )
        self.native_generation_1 = gen_dir.name
        self.record(
            "native_setup_offline_install",
            "passed",
            generation=self.native_generation_1,
        )

    def native_setup_bridge_wizard_commit(self):
        if self.setup_exe is None:
            return
        from core.platform.security import verify_owner_only
        from services.distribution.installation import active_generation_dir

        gen_dir = active_generation_dir(self.native_layout)
        _require(gen_dir is not None, "missing native active generation before setup_bridge smoke")
        python_exe = gen_dir / "runtime" / "Scripts" / "python.exe"
        bridge_script = gen_dir / "source" / "services" / "distribution" / "setup_bridge.py"
        layout_dict = self._native_layout_dict()

        defaults_res = _run(
            [str(python_exe), "-I", "-X", "utf8", str(bridge_script), "--action", "load_defaults"],
            env=self.native_env,
            input_text=json.dumps({"layout": layout_dict}),
            timeout=120,
        )
        defaults_json = _parse_json_output(defaults_res.stdout, "setup_bridge load_defaults")
        _require(
            defaults_json.get("ok") is True and defaults_json.get("installed") is True,
            f"unexpected load_defaults result: {defaults_json}",
        )

        commit_payload = {
            "layout": layout_dict,
            "topology": {"agent": True, "converse": False, "decisions": False},
            "agent": {
                "adapter": "lmstudio",
                "endpoint": "http://127.0.0.1:1234",
                "model": "qualification-no-provider",
                "allow_cloud": False,
            },
            "allow_existing": False,
        }
        commit_res = _run(
            [str(python_exe), "-I", "-X", "utf8", str(bridge_script), "--action", "commit_setup"],
            env=self.native_env,
            input_text=json.dumps(commit_payload),
            timeout=120,
        )
        commit_json = _parse_json_output(commit_res.stdout, "setup_bridge commit_setup")
        _require(commit_json.get("ok") is True, f"setup_bridge commit_setup failed: {commit_json}")
        receipt = commit_json.get("receipt", {})
        _require(
            receipt.get("ready") is False and receipt.get("provider_connection") == "not_checked",
            f"unexpected commit_setup receipt: {commit_json}",
        )
        verify_owner_only(
            self.native_layout.data / "service-tokens.json", label="native service-tokens.json"
        )
        verify_owner_only(self.native_layout.config, label="native config.json")
        self.native_config_digest = _file_digest(self.native_layout.config)

        doctor_res = _run(
            [str(python_exe), "-I", "-X", "utf8", str(bridge_script), "--action", "doctor"],
            env=self.native_env,
            input_text=json.dumps({"layout": layout_dict, "probe_services": False}),
            timeout=120,
        )
        doctor_json = _parse_json_output(doctor_res.stdout, "setup_bridge doctor")
        _require(doctor_json.get("ok") is True, f"setup_bridge doctor failed: {doctor_json}")
        checks = doctor_json.get("report", {}).get("checks", {})
        _require(
            checks.get("managed_install", {}).get("status") == "pass",
            f"doctor managed_install failed: {checks}",
        )
        _require(
            checks.get("sandbox_isolation", {}).get("status") == "pass",
            f"doctor sandbox_isolation failed: {checks}",
        )
        self.record(
            "setup_bridge_wizard_commit",
            "passed",
            provider_contacted=False,
            acl_verified=True,
        )

    def native_setup_uninstall(self):
        if self.setup_exe is None:
            return
        un_res = _run(
            [*self._native_setup_common_args(), "--uninstall", "--yes"],
            env=self.native_env,
            timeout=120,
        )
        un_json = _parse_json_output(un_res.stdout, "kinaiya-setup.exe --uninstall")
        _require(un_json.get("ok") is True, f"kinaiya-setup uninstall failed: {un_json}")
        _require(
            not (self.native_layout.install / "current.json").exists(),
            "current.json remained after kinaiya-setup --uninstall",
        )
        _require(
            not (self.native_layout.bin / "kinaiya.cmd").exists(),
            "kinaiya.cmd remained after kinaiya-setup --uninstall",
        )
        _require(
            self.native_layout.config.is_file() and self.native_layout.data.is_dir(),
            "user config/data removed by default uninstall",
        )
        _require(
            _file_digest(self.native_layout.config) == self.native_config_digest,
            "config modified during uninstall",
        )
        self.record("native_setup_uninstall", "passed", data_retained=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, required=True, help="New empty disposable directory")
    parser.add_argument("--evidence", type=Path, required=True, help="JSON evidence output path")
    parser.add_argument(
        "--channel",
        choices=("stable", "nightly"),
        default="nightly",
        help="Release channel for local qualification fixtures (default: nightly)",
    )
    parser.add_argument(
        "--setup-exe",
        type=Path,
        default=None,
        help="Path to built kinaiya-setup.exe (defaults to KINAIYA_SETUP_EXE env var)",
    )
    parser.add_argument(
        "--build-setup",
        action="store_true",
        help="Build native/windows via CMake if --setup-exe / KINAIYA_SETUP_EXE is not provided",
    )
    parser.add_argument(
        "--require-native-setup",
        action="store_true",
        help="Fail closed if kinaiya-setup.exe is unavailable instead of skipping native setup checks",
    )
    args = parser.parse_args(argv)
    if platform.system() != "Windows":
        parser.exit(2, "qualification requires native Windows\n")
    if sys.getwindowsversion().build < 22000:
        parser.exit(2, "qualification requires Windows 11 (build >= 22000)\n")
    if args.root.exists():
        parser.exit(2, "--root must not exist; use a new disposable directory\n")
    args.root.mkdir(parents=True)
    os.environ["TMP"] = str(args.root)
    os.environ["TEMP"] = str(args.root)
    try:
        setup_exe = _resolve_setup_exe(args, args.root.resolve())
    except QualificationError as exc:
        shutil.rmtree(args.root, ignore_errors=True)
        parser.exit(2, f"{exc}\n")
    qualification = Qualification(
        args.root.resolve(),
        channel=args.channel,
        setup_exe=setup_exe,
    )
    evidence = {
        "source_sha": qualification.sha,
        "setup_exe": str(setup_exe) if setup_exe else None,
        "host": {
            "platform": "Windows",
            "windows_build": int(sys.getwindowsversion().build),
            "architecture": platform.machine(),
            "python": platform.python_version(),
            "runner": os.environ.get("RUNNER_NAME", "unknown"),
            "image": os.environ.get("ImageOS", "unknown"),
        },
        "fixtures": "local unqualified nightly bundles built from source_sha; not a published release",
        "checks": qualification.checks,
    }
    steps = [
        qualification.install_ps1_refusals,
        qualification.preflight,
        qualification.build_bundles,
        qualification.tampered_digest_refused,
        qualification.clean_install,
        qualification.rerun_is_current,
        qualification.configure,
        qualification.interrupted_update_recovers,
        qualification.concurrent_update_refused,
        qualification.update,
        qualification.dirty_source_refused,
        qualification.older_release_refused,
        qualification.sandbox_denials,
        qualification.services,
        qualification.rollback,
        qualification.uninstall,
        qualification.native_setup_preflight,
        qualification.native_setup_offline_install,
        qualification.native_setup_bridge_wizard_commit,
        qualification.native_setup_uninstall,
    ]
    status = 0
    try:
        for step in steps:
            step()
        evidence["result"] = "passed"
    except Exception as exc:  # noqa: BLE001 -- record the exact failure as evidence
        evidence["result"] = "failed"
        evidence["failure"] = f"{type(exc).__name__}: {exc}"[:2000]
        status = 1
    finally:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"result": evidence["result"], "failure": evidence.get("failure")}))
        if status == 0:
            shutil.rmtree(args.root, ignore_errors=True)
    return status


if __name__ == "__main__":
    raise SystemExit(main())

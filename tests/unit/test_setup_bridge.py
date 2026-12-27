"""Black-box acceptance & regression tests for services.distribution.setup_bridge (SPEC §5.1)."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import re
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path
from typing import Any

import pytest

from core.platform.security import verify_owner_only
from packages.distribution.releases import ROOT, release_tag
from services.distribution.credentials import LocalCredentialsStore, default_providers_env_path
from services.distribution.installation import IS_WINDOWS, Layout

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_PATH = REPO_ROOT / "services" / "distribution" / "setup_bridge.py"


def _layout_payload(layout: Layout) -> dict[str, str]:
    return {
        "install": str(layout.install),
        "data": str(layout.data),
        "config": str(layout.config),
        "workspace": str(layout.workspace),
        "cache": str(layout.cache),
        "bin": str(layout.bin),
    }


def _make_layout(tmp_path: Path, name: str = "home") -> Layout:
    home = tmp_path / name
    if IS_WINDOWS:
        base = home / "AppData" / "Local" / "Kinaiya"
        return Layout(
            install=base / "install",
            data=base / "data",
            config=base / "config" / "config.json",
            workspace=home / "Kinaiya Workspace",
            cache=base / "cache",
            bin=base / "bin",
        )
    return Layout.for_home(home)


def _run_bridge(
    action: str,
    payload: dict[str, Any] | str,
    *,
    timeout: int = 30,
) -> tuple[int, dict[str, Any], subprocess.CompletedProcess[str]]:
    raw_in = payload if isinstance(payload, str) else json.dumps(payload)
    proc = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(BRIDGE_PATH), "--action", action],
        input=raw_in,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    parsed = json.loads(proc.stdout.strip())
    return proc.returncode, parsed, proc


class _MockOpenAIServer:
    """Thread-safe local loopback HTTP server for /models and /chat/completions or /responses."""

    def __init__(self, *, models: list[str] | None = None, inference_ok: bool = True) -> None:
        self.models = models if models is not None else ["local-test-model", "second-model"]
        self.inference_ok = inference_ok
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append(
                    {
                        "method": "GET",
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                    }
                )
                if self.path.endswith("/models"):
                    body = json.dumps({"data": [{"id": m} for m in outer.models]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                outer.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "body": raw.decode("utf-8", errors="replace"),
                    }
                )
                if not outer.inference_ok:
                    self.send_response(500)
                    self.end_headers()
                    return
                if self.path.endswith("/responses"):
                    payload = {"status": "completed", "output": [{"type": "message"}]}
                else:
                    payload = {"choices": [{"message": {"role": "assistant", "content": "pong"}}]}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _MockOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_setup_bridge_rejects_oversized_malformed_and_invalid_inputs() -> None:
    # Oversized stdin (> 256 KiB)
    oversized = json.dumps({"padding": "x" * (256 * 1024 + 64)})
    rc, resp, _ = _run_bridge("load_defaults", oversized)
    assert rc != 0
    assert resp["ok"] is False
    assert resp.get("error")

    # Malformed JSON and non-object JSON
    for bad in ("{not-json", "[]", "123", '{"a": 1, "a": 2}'):
        rc, resp, _ = _run_bridge("load_defaults", bad)
        assert rc != 0
        assert resp["ok"] is False
        assert resp.get("error")

    # Unknown action
    proc = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(BRIDGE_PATH), "--action", "nonexistent_action"],
        input="{}",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode != 0
    if proc.stdout.strip().startswith("{"):
        assert json.loads(proc.stdout.strip())["ok"] is False


def test_setup_bridge_preflight_and_non_disjoint_refusal(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)
    rc, resp, _ = _run_bridge("preflight", _layout_payload(layout))
    assert rc == 0, resp
    assert resp["ok"] is True
    assert resp["sandbox_probe"] in {"passed", "pending_dependencies"}
    assert "python" in resp and "architecture" in resp
    if IS_WINDOWS:
        assert resp["platform"] == "windows"
        assert resp["windows_build"] >= 22000

    # Non-disjoint layout must fail closed
    bad_payload = _layout_payload(layout)
    bad_payload["workspace"] = str(layout.install / "nested_ws")
    rc, resp, _ = _run_bridge("preflight", bad_payload)
    assert rc != 0
    assert resp["ok"] is False
    assert resp.get("error")


def test_setup_bridge_commit_enforces_topology_and_agent_adapter_rules(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)

    # Converse=True without Decisions=True must be refused without mutating config.json
    rc, resp, _ = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout),
            "topology": {"agent": True, "converse": True, "decisions": False},
            "agent": {
                "adapter": "lmstudio",
                "endpoint": "http://127.0.0.1:1234",
                "model": "qwen2.5-7b-instruct",
                "allow_cloud": False,
            },
            "allow_existing": False,
        },
    )
    assert rc != 0
    assert resp["ok"] is False
    assert not layout.config.exists()

    # Agent adapter 'compatible' must be refused (#335)
    rc, resp, _ = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout),
            "topology": {"agent": True, "converse": False, "decisions": False},
            "agent": {
                "adapter": "compatible",
                "endpoint": "http://127.0.0.1:1234",
                "model": "qwen2.5-7b-instruct",
                "allow_cloud": False,
            },
            "allow_existing": False,
        },
    )
    assert rc != 0
    assert resp["ok"] is False
    assert "compatible" in resp["error"].lower() or "prepare_complete" in resp["error"].lower()
    assert not layout.config.exists()


def test_setup_bridge_lmstudio_omits_credential_env_and_protects_secrets(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)
    secret = "sk-synthetic-lmstudio-ignored-1234567890"

    # Even if a credential_action is supplied alongside lmstudio, config.json must keep
    # credential_env / api_key_env omitted for lmstudio, and secrets must never leak to stdout.
    rc, resp, proc = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout),
            "topology": {"agent": True, "converse": False, "decisions": False},
            "agent": {
                "adapter": "lmstudio",
                "endpoint": "http://127.0.0.1:1234",
                "model": "local-qwen-model",
                "allow_cloud": False,
            },
            "credential_action": {
                "action": "set",
                "profile_id": "p01",
                "endpoint": "http://127.0.0.1:1234",
                "api_key": secret,
                "name": "LM Studio (Local)",
            },
            "allow_existing": False,
        },
    )
    assert rc == 0, resp
    assert resp["ok"] is True
    assert secret not in proc.stdout
    assert secret not in proc.stderr

    cfg = json.loads(layout.config.read_text(encoding="utf-8"))
    agent_cfg = cfg["providers"]["agent"]
    assert agent_cfg["kind"] == "lmstudio"
    assert agent_cfg.get("api_key_env") is None
    assert "api_key" not in agent_cfg
    assert (layout.data / "service-tokens.json").is_file()
    if IS_WINDOWS:
        verify_owner_only(layout.config, label="config.json")
        verify_owner_only(layout.data / "service-tokens.json", label="service-tokens.json")


def test_setup_bridge_meta_secret_hygiene_reconfigure_and_load_defaults(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)
    secret = "sk-synthetic-meta-cloud-secret-987654321"

    rc, resp, proc = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout),
            "topology": {"agent": True, "converse": True, "decisions": True},
            "agent": {
                "adapter": "meta",
                "endpoint": "https://api.muse.kinaiya.io/v1",
                "model": "muse-agent-v1",
                "allow_cloud": True,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
            },
            "converse": {
                "adapter": "compatible",
                "endpoint": "http://127.0.0.1:1234",
                "model": "local-converse-model",
                "allow_cloud": False,
            },
            "decisions": {
                "adapter": "compatible",
                "endpoint": "http://127.0.0.1:1234",
                "model": "local-decisions-model",
                "allow_cloud": False,
            },
            "credential_action": {
                "action": "set",
                "profile_id": "p01",
                "endpoint": "https://api.muse.kinaiya.io/v1",
                "api_key": secret,
                "name": "Meta / Muse Cloud",
            },
            "allow_existing": False,
        },
    )
    assert rc == 0, resp
    assert resp["ok"] is True
    assert secret not in proc.stdout
    assert secret not in proc.stderr

    # Secret must live in providers.env only, never in config.json
    cfg_text = layout.config.read_text(encoding="utf-8")
    assert secret not in cfg_text
    cfg = json.loads(cfg_text)
    assert cfg["providers"]["agent"]["api_key_env"] == "KINAIYA_PROVIDER_P01_API_KEY"
    assert cfg["providers"]["decisions"]["model"] == "local-decisions-model"

    env_path = default_providers_env_path(layout)
    assert env_path.is_file()
    store = LocalCredentialsStore(env_path)
    assert store.get_api_key("p01") == secret
    if IS_WINDOWS:
        verify_owner_only(env_path, label="providers.env")
        verify_owner_only(layout.config, label="config.json")
        verify_owner_only(layout.data / "service-tokens.json", label="service-tokens.json")

    # load_defaults reflects configured topology and redacted profiles without exposing secrets
    rc, defaults_resp, defaults_proc = _run_bridge(
        "load_defaults",
        {"layout": _layout_payload(layout)},
    )
    assert rc == 0, defaults_resp
    assert defaults_resp["ok"] is True
    assert defaults_resp["configured"] is True
    assert defaults_resp["effective_topology"] == {
        "agent": True,
        "converse": True,
        "decisions": True,
    }
    assert secret not in defaults_proc.stdout
    assert "ports" in defaults_resp and "session" in defaults_resp["ports"]

    # Reconfigure model section only while preserving converse & decisions
    rc, reconf_resp, reconf_proc = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout),
            "section": "model",
            "topology": {"agent": True, "converse": True, "decisions": True},
            "agent": {
                "adapter": "lmstudio",
                "endpoint": "http://127.0.0.1:1234",
                "model": "updated-agent-model",
                "allow_cloud": False,
            },
            "allow_existing": True,
        },
    )
    assert rc == 0, reconf_resp
    assert reconf_resp["ok"] is True
    assert secret not in reconf_proc.stdout
    updated_cfg = json.loads(layout.config.read_text(encoding="utf-8"))
    assert updated_cfg["providers"]["agent"]["model"] == "updated-agent-model"
    assert updated_cfg["providers"]["converse"]["model"] == "local-converse-model"
    assert updated_cfg["providers"]["decisions"]["model"] == "local-decisions-model"


def test_setup_bridge_discover_models_and_probe_resolve_saved_key_without_leaking(
    tmp_path: Path,
) -> None:
    layout = _make_layout(tmp_path)
    secret = "sk-synthetic-loopback-bearer-55555555"
    env_path = default_providers_env_path(layout)
    LocalCredentialsStore(env_path).set_profile_key(
        "p01",
        secret,
        name="Local Auth Test",
        base_url="http://127.0.0.1:1234",
    )

    with _MockOpenAIServer(models=["model-alpha", "model-beta"]) as srv:
        endpoint = f"http://127.0.0.1:{srv.port}/v1"

        # 1. discover_models resolves p01 secret from providers.env when api_key is omitted
        rc, disc_resp, disc_proc = _run_bridge(
            "discover_models",
            {
                "layout": _layout_payload(layout),
                "profile_id": "p01",
                "name": "Local Auth Test",
                "base_url": endpoint,
                "adapter_kind": "lmstudio",
                "allow_cloud": False,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
            },
        )
        assert rc == 0, disc_resp
        assert disc_resp["ok"] is True
        assert disc_resp["status"] == "ok"
        assert disc_resp["models"] == ["model-alpha", "model-beta"]
        assert disc_resp["manual_fallback_required"] is False
        assert secret not in disc_proc.stdout
        assert secret not in disc_proc.stderr
        assert srv.requests[-1]["authorization"] == f"Bearer {secret}"

        # 2. Remote endpoint without allow_cloud must require disclosure and make zero requests
        req_count_before = len(srv.requests)
        rc, remote_resp, _ = _run_bridge(
            "discover_models",
            {
                "layout": _layout_payload(layout),
                "profile_id": "p02",
                "name": "Remote Unconsented",
                "base_url": "https://api.example.invalid/v1",
                "adapter_kind": "meta",
                "allow_cloud": False,
            },
        )
        assert len(srv.requests) == req_count_before
        if rc == 0:
            assert remote_resp["status"] == "disclosure_required"
            assert remote_resp["manual_fallback_required"] is True
        else:
            assert remote_resp["ok"] is False

        # 3. probe_connection with run_inference_probe=False -> metadata_verified only (ready=False)
        rc, meta_resp, meta_proc = _run_bridge(
            "probe_connection",
            {
                "layout": _layout_payload(layout),
                "endpoint": endpoint,
                "model": "model-alpha",
                "role": "agent",
                "adapter_kind": "meta",
                "allow_cloud": True,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
                "run_inference_probe": False,
            },
        )
        assert rc == 0, meta_resp
        assert meta_resp["ok"] is True
        probe = meta_resp["probe"]
        assert probe["overall_readiness"] == "metadata_verified"
        assert probe["ready"] is False
        assert probe["inference_probe"] == "skipped"
        assert secret not in meta_proc.stdout
        assert secret not in meta_proc.stderr
        assert srv.requests[-1]["authorization"] == f"Bearer {secret}"

        # 4. probe_connection with run_inference_probe=True -> inference_verified (ready=True)
        rc, inf_resp, inf_proc = _run_bridge(
            "probe_connection",
            {
                "layout": _layout_payload(layout),
                "endpoint": endpoint,
                "model": "model-alpha",
                "role": "agent",
                "adapter_kind": "meta",
                "allow_cloud": True,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
                "run_inference_probe": True,
            },
        )
        assert rc == 0, inf_resp
        assert inf_resp["ok"] is True
        inf_probe = inf_resp["probe"]
        assert inf_probe["overall_readiness"] == "inference_verified"
        assert inf_probe["ready"] is True
        assert inf_probe["inference_probe"] == "verified"
        assert secret not in inf_proc.stdout
        assert secret not in inf_proc.stderr
        assert srv.requests[-1]["method"] == "POST"
        assert srv.requests[-1]["authorization"] == f"Bearer {secret}"


def test_setup_bridge_doctor_recover_rollback_and_uninstall_contracts(tmp_path: Path) -> None:
    layout = _make_layout(tmp_path)
    secret = "sk-synthetic-doctor-secret-424242"

    # Commit initial config so doctor inspects a configured layout
    rc, resp, _ = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout),
            "topology": {"agent": True, "converse": False, "decisions": False},
            "agent": {
                "adapter": "meta",
                "endpoint": "https://api.muse.kinaiya.io/v1",
                "model": "muse-v1",
                "allow_cloud": True,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
            },
            "credential_action": {
                "action": "set",
                "profile_id": "p01",
                "endpoint": "https://api.muse.kinaiya.io/v1",
                "api_key": secret,
                "name": "Meta",
            },
            "allow_existing": False,
        },
    )
    assert rc == 0, resp

    # Doctor returns structured report with no secrets
    rc, doc_resp, doc_proc = _run_bridge(
        "doctor",
        {"layout": _layout_payload(layout), "probe_services": False},
    )
    assert rc == 0, doc_resp
    assert doc_resp["ok"] is True
    assert "checks" in doc_resp["report"]
    assert secret not in doc_proc.stdout

    # Recover on clean layout returns nothing_to_recover
    rc, rec_resp, _ = _run_bridge("recover", {"layout": _layout_payload(layout)})
    assert rc == 0, rec_resp
    assert rec_resp["ok"] is True
    assert rec_resp["result"]["action"] == "nothing_to_recover"

    # Rollback rejects malformed generation ID
    rc, rb_resp, _ = _run_bridge(
        "rollback",
        {"layout": _layout_payload(layout), "generation": "../bad"},
    )
    assert rc != 0
    assert rb_resp["ok"] is False

    # Uninstall with delete_data=True without confirmation='DELETE' must refuse
    rc, un_bad, _ = _run_bridge(
        "uninstall",
        {
            "layout": _layout_payload(layout),
            "delete_data": True,
            "confirmation": "no",
        },
    )
    assert rc != 0
    assert un_bad["ok"] is False
    assert layout.data.exists()


def test_setup_bridge_stage_runtime_refuses_tampered_source_and_symlink_desktop_zip(
    tmp_path: Path,
) -> None:
    from services.distribution.installation import stage_runtime as install_stage_runtime

    bundle = tmp_path / "bundle"
    bundle.mkdir()

    sha = "a" * 40
    identity = {
        "schema_version": 1,
        "channel": "nightly",
        "version": f"0.1.0-nightly.1+{sha[:12]}",
        "build_number": 1,
        "source_sha": sha,
        "protocol_min": 1,
        "protocol_max": 1,
        "state_schema": 1,
        "min_updater": 1,
    }
    tag = release_tag(identity)
    src_name = f"kinaiya-{tag}-source.tar.gz"
    src_path = bundle / src_name
    with tarfile.open(src_path, "w:gz", format=tarfile.USTAR_FORMAT) as tf:
        for name, data in (
            ("pyproject.toml", b"[project]\nname='kinaiya'\n"),
            ("requirements-runtime.lock", b"# lock\n"),
            ("LICENSE", b"Apache-2.0\n"),
            ("release-identity.json", json.dumps(identity).encode("utf-8")),
            ("release-inventory.json", b"{}"),
        ):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))

    valid_src_bytes = src_path.read_bytes()
    desktop_name = f"kinaiya-{tag}-windows-x86_64-desktop.zip"
    bad_zip = bundle / desktop_name
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zi = zipfile.ZipInfo("evil_link")
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "/outside")
    bad_zip_bytes = bad_zip.read_bytes()

    manifest_source_only = {
        **identity,
        "artifacts": [
            {
                "name": src_name,
                "platform": "linux",
                "architecture": "any",
                "url": f"{ROOT}/download/{tag}/{src_name}",
                "sha256": hashlib.sha256(valid_src_bytes).hexdigest(),
                "size": len(valid_src_bytes),
            }
        ],
    }
    manifest_with_desktop = {
        **identity,
        "artifacts": [
            *manifest_source_only["artifacts"],
            {
                "name": desktop_name,
                "platform": "windows",
                "architecture": "x86_64",
                "role": "desktop",
                "url": f"{ROOT}/download/{tag}/{desktop_name}",
                "sha256": hashlib.sha256(bad_zip_bytes).hexdigest(),
                "size": len(bad_zip_bytes),
            },
        ],
    }

    # 1. Valid source + symlink desktop_zip refused via installation.stage_runtime & setup_bridge
    layout_zip = _make_layout(tmp_path, "home_zip")
    with pytest.raises(Exception, match="symlink|Unsafe|desktop"):
        install_stage_runtime(
            layout_zip,
            manifest_with_desktop,
            archive=src_path,
            desktop_zip=bad_zip,
            prepare=lambda gen, _src: (gen / "runtime").mkdir(parents=True, exist_ok=True),
            busy=lambda: False,
        )
    assert not (layout_zip.install / "current.json").exists()
    assert not (layout_zip.install / "pending.json").exists()

    rc_zip, resp_zip, _ = _run_bridge(
        "stage_runtime",
        {
            "layout": _layout_payload(layout_zip),
            "release": manifest_with_desktop,
            "archive": str(src_path),
            "desktop_zip": str(bad_zip),
        },
    )
    assert rc_zip != 0
    assert resp_zip["ok"] is False
    assert not (layout_zip.install / "current.json").exists()
    assert not (layout_zip.install / "pending.json").exists()

    # 2. Tampered source.tar.gz refused in isolation (no desktop_zip)
    layout_src = _make_layout(tmp_path, "home_src")
    src_path.write_bytes(valid_src_bytes[:-1] + bytes([valid_src_bytes[-1] ^ 0xFF]))
    rc_src, resp_src, _ = _run_bridge(
        "stage_runtime",
        {
            "layout": _layout_payload(layout_src),
            "release": manifest_source_only,
            "archive": str(src_path),
        },
    )
    assert rc_src != 0
    assert resp_src["ok"] is False
    assert not (layout_src.install / "current.json").exists()
    assert not (layout_src.install / "pending.json").exists()


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows ACL enforcement regression test")
def test_setup_bridge_rejects_users_readable_config_and_providers_env(tmp_path: Path) -> None:
    secret = "sk-synthetic-acl-regression-88888"

    # Case 1: providers.env with BUILTIN\Users (*S-1-5-32-545) Read ACE must fail closed
    layout_env = _make_layout(tmp_path, "home_env_acl")
    rc, resp, _ = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout_env),
            "topology": {"agent": True, "converse": False, "decisions": False},
            "agent": {
                "adapter": "meta",
                "endpoint": "https://api.muse.kinaiya.io/v1",
                "model": "muse-acl-v1",
                "allow_cloud": True,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
            },
            "credential_action": {
                "action": "set",
                "profile_id": "p01",
                "endpoint": "https://api.muse.kinaiya.io/v1",
                "api_key": secret,
                "name": "Meta",
            },
            "allow_existing": False,
        },
    )
    assert rc == 0, resp
    env_path = default_providers_env_path(layout_env)
    grant_env = subprocess.run(
        ["icacls", str(env_path), "/grant", "*S-1-5-32-545:(R)"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert grant_env.returncode == 0, grant_env.stdout + grant_env.stderr

    with _MockOpenAIServer(models=["acl-test-model"]) as srv:
        endpoint = f"http://127.0.0.1:{srv.port}/v1"

        rc_ld, resp_ld, _ = _run_bridge("load_defaults", {"layout": _layout_payload(layout_env)})
        assert rc_ld != 0
        assert resp_ld["ok"] is False

        rc_dm, resp_dm, _ = _run_bridge(
            "discover_models",
            {
                "layout": _layout_payload(layout_env),
                "profile_id": "p01",
                "name": "Meta",
                "base_url": endpoint,
                "adapter_kind": "meta",
                "allow_cloud": True,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
            },
        )
        assert rc_dm != 0
        assert resp_dm["ok"] is False

        rc_pc, resp_pc, _ = _run_bridge(
            "probe_connection",
            {
                "layout": _layout_payload(layout_env),
                "endpoint": endpoint,
                "model": "acl-test-model",
                "role": "agent",
                "adapter_kind": "meta",
                "allow_cloud": True,
                "credential_env": "KINAIYA_PROVIDER_P01_API_KEY",
                "run_inference_probe": False,
            },
        )
        assert rc_pc != 0
        assert resp_pc["ok"] is False
        assert srv.requests == []

    # Case 2: config.json with BUILTIN\Users (*S-1-5-32-545) Read ACE must fail closed
    layout_cfg = _make_layout(tmp_path, "home_cfg_acl")
    rc2, resp2, _ = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout_cfg),
            "topology": {"agent": True, "converse": False, "decisions": False},
            "agent": {
                "adapter": "lmstudio",
                "endpoint": "http://127.0.0.1:1234",
                "model": "local-acl-v1",
                "allow_cloud": False,
            },
            "allow_existing": False,
        },
    )
    assert rc2 == 0, resp2
    grant_cfg = subprocess.run(
        ["icacls", str(layout_cfg.config), "/grant", "*S-1-5-32-545:(R)"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert grant_cfg.returncode == 0, grant_cfg.stdout + grant_cfg.stderr

    rc_cfg, resp_cfg, _ = _run_bridge("load_defaults", {"layout": _layout_payload(layout_cfg)})
    assert rc_cfg != 0
    assert resp_cfg["ok"] is False


def test_setup_bridge_voice_pipeline_persistence_and_validation(tmp_path: Path) -> None:
    for idx, pipeline in enumerate(("duplex_experimental", "cascade", "text_only")):
        layout = _make_layout(tmp_path, f"home_vp_{idx}")
        rc, resp, _ = _run_bridge(
            "commit_setup",
            {
                "layout": _layout_payload(layout),
                "topology": {"agent": True, "converse": True, "decisions": True},
                "voice_pipeline": pipeline,
                "agent": {
                    "adapter": "lmstudio",
                    "endpoint": "http://127.0.0.1:1234",
                    "model": "qwen-vp",
                    "allow_cloud": False,
                },
                "converse": {
                    "adapter": "compatible",
                    "endpoint": "http://127.0.0.1:1234",
                    "model": "converse-vp",
                    "allow_cloud": False,
                },
                "decisions": {
                    "adapter": "compatible",
                    "endpoint": "http://127.0.0.1:1234",
                    "model": "decisions-vp",
                    "allow_cloud": False,
                },
                "allow_existing": False,
            },
        )
        assert rc == 0, resp
        cfg = json.loads(layout.config.read_text(encoding="utf-8"))
        assert cfg["distribution"]["voice_pipeline"] == pipeline

        rc_ld, resp_ld, _ = _run_bridge("load_defaults", {"layout": _layout_payload(layout)})
        assert rc_ld == 0, resp_ld
        assert resp_ld["voice_pipeline"] == pipeline

    # Invalid voice_pipeline must fail closed
    bad_layout = _make_layout(tmp_path, "home_vp_bad")
    rc_bad, resp_bad, _ = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(bad_layout),
            "topology": {"agent": True, "converse": False, "decisions": False},
            "voice_pipeline": "invalid_pipeline_mode",
            "agent": {
                "adapter": "lmstudio",
                "endpoint": "http://127.0.0.1:1234",
                "model": "qwen-vp",
                "allow_cloud": False,
            },
            "allow_existing": False,
        },
    )
    assert rc_bad != 0
    assert resp_bad["ok"] is False
    assert not bad_layout.config.exists()


def test_setup_bridge_issue_pairing_contracts_and_acl_refusal(tmp_path: Path) -> None:
    # 1. Pre-setup without service-tokens.json fails closed with tokens_missing
    empty_layout = _make_layout(tmp_path, "home_pair_empty")
    rc_miss, resp_miss, _ = _run_bridge("issue_pairing", {"layout": _layout_payload(empty_layout)})
    assert rc_miss != 0
    assert resp_miss["ok"] is False
    assert resp_miss["code"] == "tokens_missing"

    # 2. Post-setup returns XXXX-XXXX + expires_at + session_url without leaking owner token
    layout = _make_layout(tmp_path, "home_pair_ok")
    rc_set, resp_set, _ = _run_bridge(
        "commit_setup",
        {
            "layout": _layout_payload(layout),
            "topology": {"agent": True, "converse": False, "decisions": False},
            "agent": {
                "adapter": "lmstudio",
                "endpoint": "http://127.0.0.1:1234",
                "model": "qwen-pair",
                "allow_cloud": False,
            },
            "allow_existing": False,
        },
    )
    assert rc_set == 0, resp_set
    tokens_path = layout.data / "service-tokens.json"
    owner_token = json.loads(tokens_path.read_text(encoding="utf-8"))["owner"]
    assert owner_token

    rc_pair, resp_pair, proc_pair = _run_bridge(
        "issue_pairing", {"layout": _layout_payload(layout)}
    )
    assert rc_pair == 0, resp_pair
    assert resp_pair["ok"] is True
    assert re.fullmatch(r"[A-Z0-9]{4}-[A-Z0-9]{4}", resp_pair["pairing_code"])
    assert isinstance(resp_pair["expires_at"], int) and resp_pair["expires_at"] > 0
    assert resp_pair["session_url"].startswith("http://127.0.0.1:")
    assert owner_token not in proc_pair.stdout
    assert owner_token not in proc_pair.stderr

    # 3. Tampered service-tokens.json ACL (BUILTIN\Users Read ACE) must fail closed on Windows
    if IS_WINDOWS:
        grant_tok = subprocess.run(
            ["icacls", str(tokens_path), "/grant", "*S-1-5-32-545:(R)"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert grant_tok.returncode == 0, grant_tok.stdout + grant_tok.stderr
        rc_acl, resp_acl, _ = _run_bridge("issue_pairing", {"layout": _layout_payload(layout)})
        assert rc_acl != 0
        assert resp_acl["ok"] is False

"""Isolated JSON bridge between native kinaiya-setup.exe and Python distribution logic."""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if (
    not _REPO_ROOT.is_dir()
    or not (_REPO_ROOT / "services" / "distribution" / "installation.py").is_file()
):
    raise SystemExit(1)
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.platform.fs import is_reparse_point  # noqa: E402
from core.platform.security import SecurityBoundaryError, verify_owner_only  # noqa: E402
from packages.distribution.releases import ReleaseError  # noqa: E402
from services.distribution.installation import (  # noqa: E402
    IS_WINDOWS,
    InstallError,
    Layout,
    active_generation_dir,
    atomic_json,
    current_receipt,
    preflight,
    read_json,
    reconfigure_section,
    recover,
    rollback,
    setup,
    stage_runtime,
    uninstall,
)
from services.distribution.wizard_summary import (  # noqa: E402
    redact_secrets,
    sanitize_completion_receipt,
)

MAX_STDIN_BYTES = 256 * 1024
VALID_VOICE_PIPELINES = ("cascade", "duplex_experimental", "text_only")
VALID_ACTIONS = (
    "preflight",
    "stage_runtime",
    "load_defaults",
    "discover_models",
    "commit_setup",
    "probe_connection",
    "issue_pairing",
    "doctor",
    "recover",
    "rollback",
    "uninstall",
)


class BridgeError(RuntimeError):
    """Structured refusal emitted as JSON with non-zero exit status."""

    def __init__(self, message: str, code: str = "bridge_error") -> None:
        super().__init__(message)
        self.code = code


def _ensure_fastapi_stub_if_absent() -> None:
    """Allow setup/defaults bridge calls on host Python before venv wheels are active."""
    if importlib.util.find_spec("fastapi") is None and "fastapi" not in sys.modules:
        fa = types.ModuleType("fastapi")
        fa.Depends = lambda *args, **kwargs: None  # type: ignore[attr-defined]
        fa.FastAPI = object  # type: ignore[attr-defined]
        fa.Header = lambda *args, **kwargs: None  # type: ignore[attr-defined]
        fa.HTTPException = Exception  # type: ignore[attr-defined]
        fa.Query = lambda *args, **kwargs: None  # type: ignore[attr-defined]
        fa.Request = object  # type: ignore[attr-defined]
        sys.modules["fastapi"] = fa


def _collect_secrets(value: Any, out: list[str]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if k in {"api_key", "secret", "token", "password", "authorization"} and isinstance(
                v, str
            ):
                cleaned = v.strip()
                if len(cleaned) >= 4:
                    out.append(cleaned)
            else:
                _collect_secrets(v, out)
    elif isinstance(value, list):
        for item in value:
            _collect_secrets(item, out)


def _scrub(text: str, secrets_list: list[str]) -> str:
    cleaned = redact_secrets(text)
    for sec in secrets_list:
        if sec and sec in cleaned:
            cleaned = cleaned.replace(sec, "[REDACTED]")
    return cleaned


def _write_json_stdout(payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(encoded)
        buf.flush()
    else:
        sys.stdout.write(encoded.decode("utf-8"))
        sys.stdout.flush()


def _read_stdin_json() -> dict[str, Any]:
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        raw_bytes = buf.read(MAX_STDIN_BYTES + 1)
    else:
        raw_bytes = sys.stdin.read(MAX_STDIN_BYTES + 1).encode("utf-8")

    if len(raw_bytes) > MAX_STDIN_BYTES:
        raise BridgeError("Input payload exceeds 256 KiB bound", "input_too_large")
    if not raw_bytes.strip():
        return {}
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BridgeError("Input payload must be valid UTF-8", "invalid_utf8") from exc

    def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, val in pairs:
            if key in result:
                raise BridgeError("Duplicate JSON key in input payload", "malformed_json")
            result[key] = val
        return result

    try:
        parsed = json.loads(raw_text, object_pairs_hook=_unique_pairs)
    except BridgeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise BridgeError("Malformed JSON input payload", "malformed_json") from exc

    if not isinstance(parsed, dict):
        raise BridgeError("Input payload must be a JSON object", "invalid_input")
    return parsed


def _parse_layout(raw: Any) -> Layout:
    if not isinstance(raw, dict):
        raise BridgeError("Missing or invalid layout mapping", "invalid_layout")
    fields: dict[str, Path] = {}
    for key in ("install", "data", "config", "workspace", "cache", "bin"):
        val = raw.get(key)
        if not isinstance(val, str) or not val.strip():
            raise BridgeError(f"Layout field {key!r} must be a non-empty path", "invalid_layout")
        fields[key] = Path(val)
    layout = Layout(**fields)
    layout.validate()
    return layout


def _verify_config_owner_only(layout: Layout) -> None:
    if IS_WINDOWS and os.path.lexists(layout.config):
        verify_owner_only(layout.config, is_dir=False, label="config.json")


def _resolve_saved_api_key(
    layout: Layout | None,
    *,
    explicit_api_key: str | None,
    credential_env: str | None,
    profile_id: str | None,
) -> str:
    if isinstance(explicit_api_key, str) and explicit_api_key.strip():
        return explicit_api_key.strip()
    if isinstance(credential_env, str) and credential_env.strip():
        env_val = os.environ.get(credential_env.strip(), "")
        if env_val:
            return env_val
    if layout is not None:
        from services.distribution.credentials import LocalCredentialsStore

        for filename in ("providers.env", "custom_providers.env"):
            env_path = layout.data / filename
            if not os.path.lexists(env_path):
                continue
            if is_reparse_point(env_path) or not env_path.is_file():
                raise BridgeError(f"Unsafe credential file: {filename}", "security_boundary_error")
            if IS_WINDOWS:
                verify_owner_only(env_path, is_dir=False, label=str(env_path))
            store = LocalCredentialsStore(env_path)
            env_map = store.load_env_map()
            if isinstance(credential_env, str) and credential_env.strip():
                hit = env_map.get(credential_env.strip(), "")
                if hit:
                    return hit
            if isinstance(profile_id, str) and profile_id.strip():
                hit = store.get_api_key(profile_id.strip())
                if hit:
                    return hit
    return ""


def _action_preflight(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    raw_layout = payload.get("layout") if "layout" in payload else payload
    layout = _parse_layout(raw_layout)
    result = preflight(layout)
    return {"ok": True, **result}


def _action_stage_runtime(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    layout = _parse_layout(payload.get("layout"))
    release = payload.get("release")
    if not isinstance(release, dict):
        raise BridgeError("stage_runtime requires a release manifest object", "invalid_release")
    archive = payload.get("archive")
    source_dir = payload.get("source_dir")
    desktop_zip = payload.get("desktop_zip")
    setup_exe = payload.get("setup_exe")
    desktop_launcher_exe = payload.get("desktop_launcher_exe")
    result = stage_runtime(
        layout,
        release,
        archive=archive,
        source_dir=source_dir,
        desktop_zip=desktop_zip,
        setup_exe=setup_exe,
        desktop_launcher_exe=desktop_launcher_exe,
    )
    return {"ok": True, **result}


def _action_load_defaults(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    _ensure_fastapi_stub_if_absent()
    from services.common.topology import SubsystemTopology
    from services.distribution.credentials import default_providers_env_path
    from services.distribution.model_picker import load_stored_profiles
    from services.distribution.start_supervisor import (  # noqa: F401
        RUNNING_STATE_FILENAME,
        required_service_ports,
    )
    from services.distribution.wizard_navigation import load_existing_setup_defaults

    layout = _parse_layout(payload.get("layout"))
    _verify_config_owner_only(layout)
    installed = False
    generation: str | None = None
    release: dict[str, Any] | None = None
    if layout.install.exists():
        receipt = current_receipt(layout)
        active_gen = active_generation_dir(layout)
        if receipt is not None and active_gen is not None:
            installed = True
            generation = active_gen.name
            release = receipt.get("release")

    configured = os.path.lexists(layout.config) and not is_reparse_point(layout.config)
    defaults = load_existing_setup_defaults(layout)
    env_path = default_providers_env_path(layout)
    profiles = load_stored_profiles(
        env_path=env_path if env_path.exists() and not is_reparse_point(env_path) else None,
        config_path=layout.config if configured else None,
        include_starter_presets=True,
    )
    serialized_profiles = [
        {
            "profile_id": prof.profile_id,
            "name": prof.name,
            "base_url": prof.base_url,
            "adapter_kind": prof.adapter_kind,
            "credential_env": prof.credential_env,
            "allow_cloud": bool(prof.allow_cloud),
            "enabled": bool(prof.enabled),
            "selected_model": prof.selected_model,
            "discovered_models": list(prof.discovered_models),
            "models_path": prof.models_path,
            "has_api_key": bool(prof.api_key),
        }
        for prof in profiles
    ]

    if configured:
        from services.settings.subsystems import CoreSubsystemUnavailable, effective_config

        raw_cfg = read_json(layout.config)
        if not isinstance(raw_cfg, dict):
            raise InstallError("Malformed configuration; preserve files for recovery")
        try:
            eff_cfg = effective_config(raw_cfg, layout.data, layout.workspace)
            topology = SubsystemTopology.from_config(eff_cfg)
        except (CoreSubsystemUnavailable, ValueError, OSError):
            raise InstallError("Core subsystem selection is invalid or unavailable") from None
        ports = required_service_ports(eff_cfg)
        dist_cfg = eff_cfg.get("distribution") if isinstance(eff_cfg, dict) else None
        raw_vp = dist_cfg.get("voice_pipeline") if isinstance(dist_cfg, dict) else None
        voice_pipeline = (
            raw_vp
            if isinstance(raw_vp, str) and raw_vp in VALID_VOICE_PIPELINES
            else ("cascade" if topology.converse else "text_only")
        )
    else:
        topology = SubsystemTopology(True, False, False)
        ports = {"session": 8760, "agent": 8761, "web": 8780}
        voice_pipeline = "text_only"

    return {
        "ok": True,
        "installed": installed,
        "configured": configured,
        "generation": generation,
        "release": release,
        "defaults": defaults,
        "profiles": serialized_profiles,
        "effective_topology": {
            "agent": topology.agent,
            "converse": topology.converse,
            "decisions": topology.decisions,
        },
        "topology_mode": topology.mode,
        "voice_pipeline": voice_pipeline,
        "ports": ports,
    }


def _action_discover_models(payload: dict[str, Any], secrets_list: list[str]) -> dict[str, Any]:
    from services.distribution.model_picker import (
        ProviderProfileChoice,
        discover_profile_models,
    )

    layout = _parse_layout(payload["layout"]) if isinstance(payload.get("layout"), dict) else None
    if layout is not None:
        _verify_config_owner_only(layout)
    profile_id = str(payload.get("profile_id") or "p01").strip().lower()
    name = str(payload.get("name") or profile_id.upper()).strip()
    base_url = str(payload.get("base_url") or payload.get("endpoint") or "").strip()
    allow_cloud = bool(payload.get("allow_cloud", False))
    adapter_kind = (
        str(
            payload.get("adapter_kind")
            or payload.get("adapter")
            or payload.get("kind")
            or ("meta" if allow_cloud else "lmstudio")
        )
        .strip()
        .lower()
    )
    credential_env = payload.get("credential_env") or payload.get("api_key_env")
    models_path = str(payload.get("models_path") or "/models").strip()
    explicit_key = payload.get("api_key")
    resolved_key = _resolve_saved_api_key(
        layout,
        explicit_api_key=explicit_key if isinstance(explicit_key, str) else None,
        credential_env=credential_env if isinstance(credential_env, str) else None,
        profile_id=profile_id,
    )
    if resolved_key:
        secrets_list.append(resolved_key)
    choice = ProviderProfileChoice(
        profile_id=profile_id,
        name=name,
        base_url=base_url,
        adapter_kind=adapter_kind,
        credential_env=str(credential_env) if credential_env else None,
        allow_cloud=allow_cloud,
        models_path=models_path,
        api_key=resolved_key,
    )
    res = discover_profile_models(choice, allow_cloud_disclosed=allow_cloud)
    return {
        "ok": True,
        "profile_id": res.profile_id,
        "models_url": res.models_url,
        "status": res.status,
        "models": list(res.models),
        "message": _scrub(res.message, secrets_list),
        "http_status": res.http_status,
        "truncated": res.truncated,
        "manual_fallback_required": res.manual_fallback_required,
    }


def _parse_topology(raw: Any):
    from services.common.topology import SubsystemTopology

    if not isinstance(raw, dict):
        raise InstallError("Topology selection must be an object")
    if "mode" in raw and raw["mode"] is not None:
        return SubsystemTopology.from_mode(raw["mode"])
    agent = raw.get("agent", True)
    converse = raw.get("converse", False)
    decisions = raw.get("decisions", converse)
    return SubsystemTopology(agent, converse, decisions)


def _extract_role_spec(
    raw: Any,
    role: str,
    *,
    env_path: Path,
    pending_env_ops: list[tuple[str, dict[str, Any]]],
    top_level_cred_action: dict[str, Any] | None,
) -> dict[str, Any] | None:
    from services.distribution.credentials import LocalCredentialsStore, profile_credential_env

    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise InstallError(f"Role configuration for {role} must be an object")
    adapter = raw.get("adapter") if "adapter" in raw else raw.get("kind")
    endpoint = raw.get("endpoint") if "endpoint" in raw else raw.get("base_url")
    model = raw.get("model")
    allow_cloud = raw.get("allow_cloud", False)
    if type(allow_cloud) is not bool:
        raise InstallError("Cloud disclosure must be an explicit boolean")
    default_adapter = ("meta" if allow_cloud else "lmstudio") if role == "agent" else "compatible"
    effective_adapter = (
        adapter.strip().lower() if isinstance(adapter, str) and adapter.strip() else default_adapter
    )
    profile_id = str(raw.get("profile_id") or "p01").strip().lower()
    cred_mode = str(raw.get("credential_mode") or "").strip().lower()
    cred_env = raw.get("credential_env") if "credential_env" in raw else raw.get("api_key_env")
    api_key = raw.get("api_key")

    if effective_adapter == "lmstudio":
        # Native LM Studio loopback adapter must keep credential_env=None on config.json.
        effective_cred_env = None
    elif cred_mode in {"none", "skip", "remove"}:
        effective_cred_env = None
    elif cred_mode in {"save_env", "set"}:
        effective_cred_env = (
            str(cred_env)
            if isinstance(cred_env, str) and cred_env
            else profile_credential_env(profile_id)
        )
    elif cred_mode == "keep":
        if isinstance(cred_env, str) and cred_env:
            effective_cred_env = cred_env
        elif (
            env_path.exists()
            and not is_reparse_point(env_path)
            and LocalCredentialsStore(env_path).has_api_key(profile_id)
        ):
            effective_cred_env = profile_credential_env(profile_id)
        else:
            effective_cred_env = None
    else:
        effective_cred_env = str(cred_env) if isinstance(cred_env, str) and cred_env else None
        if (
            effective_cred_env is None
            and role == "agent"
            and effective_adapter == "meta"
            and isinstance(top_level_cred_action, dict)
            and top_level_cred_action.get("action") in {"set", "keep", "env_ref"}
        ):
            ca_pid = str(top_level_cred_action.get("profile_id") or profile_id).strip().lower()
            effective_cred_env = (
                str(top_level_cred_action.get("credential_env"))
                if top_level_cred_action.get("credential_env")
                else profile_credential_env(ca_pid)
            )

    if cred_mode in {"save_env", "set"} and isinstance(api_key, str) and api_key.strip():
        pending_env_ops.append(
            (
                "set",
                {
                    "profile_id": profile_id,
                    "api_key": api_key,
                    "name": raw.get("name"),
                    "base_url": endpoint,
                    "selected_model": model,
                },
            )
        )
    elif cred_mode == "remove":
        pending_env_ops.append(
            (
                "remove",
                {
                    "profile_id": profile_id,
                    "name": raw.get("name"),
                    "base_url": endpoint,
                },
            )
        )

    out: dict[str, Any] = {
        "adapter": adapter if adapter is not None else default_adapter,
        "endpoint": endpoint,
        "model": model,
        "allow_cloud": allow_cloud,
        "credential_env": effective_cred_env,
    }
    if raw.get("context_tokens") is not None:
        out["context_tokens"] = raw["context_tokens"]
    if raw.get("max_tokens") is not None:
        out["max_tokens"] = raw["max_tokens"]
    if raw.get("reasoning_effort") is not None and effective_adapter != "lmstudio":
        out["reasoning_effort"] = raw["reasoning_effort"]
    if raw.get("secret_ref") is not None:
        out["secret_ref"] = raw["secret_ref"]
    return out


def _action_commit_setup(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    _ensure_fastapi_stub_if_absent()
    from services.common.topology import SubsystemTopology
    from services.distribution.credentials import LocalCredentialsStore, default_providers_env_path
    from services.distribution.wizard_navigation import validate_setup_section

    layout = _parse_layout(payload.get("layout"))
    _verify_config_owner_only(layout)
    voice_pipeline = payload.get("voice_pipeline")
    if voice_pipeline is not None and (
        not isinstance(voice_pipeline, str) or voice_pipeline not in VALID_VOICE_PIPELINES
    ):
        raise InstallError(
            f"Unsupported voice_pipeline {voice_pipeline!r}; expected one of {', '.join(VALID_VOICE_PIPELINES)}"
        )
    section = validate_setup_section(payload.get("section"))
    allow_existing = bool(payload.get("allow_existing", False))
    env_path = default_providers_env_path(layout)
    top_cred_action = (
        payload.get("credential_action")
        if isinstance(payload.get("credential_action"), dict)
        else None
    )

    if section == "services":
        topology = _parse_topology(payload.get("topology"))
        raw_result = reconfigure_section(
            layout,
            "services",
            agent=topology.agent,
            converse=topology.converse,
            decisions=topology.decisions,
        )
        cfg = read_json(layout.config)
        receipt = sanitize_completion_receipt(
            {
                **(raw_result if isinstance(raw_result, dict) else {}),
                **(cfg if isinstance(cfg, dict) else {}),
                "install": str(layout.install),
                "launcher": str(layout.bin / ("kinaiya.cmd" if IS_WINDOWS else "kinaiya")),
                "config": str(layout.config),
                "data": str(layout.data),
                "workspace": str(layout.workspace),
                "subsystems": {
                    "agent": topology.agent,
                    "converse": topology.converse,
                    "decisions": topology.decisions,
                },
            }
        )
        return {"ok": True, "receipt": receipt}

    topology = (
        _parse_topology(payload["topology"])
        if "topology" in payload and payload["topology"] is not None
        else SubsystemTopology(True, False, False)
    )
    pending_env_ops: list[tuple[str, dict[str, Any]]] = []

    agent_spec = _extract_role_spec(
        payload.get("agent"),
        "agent",
        env_path=env_path,
        pending_env_ops=pending_env_ops,
        top_level_cred_action=top_cred_action,
    )
    converse_spec = _extract_role_spec(
        payload.get("converse"),
        "converse",
        env_path=env_path,
        pending_env_ops=pending_env_ops,
        top_level_cred_action=top_cred_action,
    )
    decisions_spec = _extract_role_spec(
        payload.get("decisions"),
        "decisions",
        env_path=env_path,
        pending_env_ops=pending_env_ops,
        top_level_cred_action=top_cred_action,
    )

    if top_cred_action is not None:
        ca_action = str(top_cred_action.get("action") or "").strip().lower()
        ca_pid = str(top_cred_action.get("profile_id") or "p01").strip().lower()
        if ca_action == "set":
            ca_key = top_cred_action.get("api_key")
            if not isinstance(ca_key, str) or not ca_key.strip():
                raise InstallError("Credential action 'set' requires an API key")
            pending_env_ops.append(
                (
                    "set",
                    {
                        "profile_id": ca_pid,
                        "api_key": ca_key,
                        "name": top_cred_action.get("name"),
                        "base_url": top_cred_action.get("endpoint")
                        or (agent_spec["endpoint"] if agent_spec else None),
                        "selected_model": top_cred_action.get("model")
                        or (agent_spec["model"] if agent_spec else None),
                    },
                )
            )
        elif ca_action == "remove":
            pending_env_ops.append(
                (
                    "remove",
                    {
                        "profile_id": ca_pid,
                        "name": top_cred_action.get("name"),
                        "base_url": top_cred_action.get("endpoint"),
                    },
                )
            )

    if section == "workspace":
        raw_result = reconfigure_section(layout, "workspace")
    elif section == "model":
        if agent_spec is None:
            raise InstallError("Model reconfiguration requires 'agent' configuration")
        raw_result = reconfigure_section(
            layout,
            "model",
            endpoint=agent_spec["endpoint"],
            model=agent_spec["model"],
            adapter=agent_spec["adapter"],
            allow_cloud=agent_spec["allow_cloud"],
            credential_env=agent_spec["credential_env"],
            context_tokens=agent_spec.get("context_tokens"),
            reasoning_effort=agent_spec.get("reasoning_effort"),
        )
    elif section == "converse":
        raw_result = reconfigure_section(
            layout,
            "converse",
            agent=topology.agent,
            converse=topology.converse,
            decisions=topology.decisions,
            converse_profile=converse_spec if topology.converse else None,
            decisions_profile=decisions_spec if topology.decisions else None,
        )
    else:
        if topology.agent and agent_spec is None:
            raise InstallError("Agent configuration is required when Agent is enabled")
        if topology.converse and converse_spec is None:
            raise InstallError("Converse configuration is required when Converse is enabled")
        if topology.decisions and decisions_spec is None:
            raise InstallError("Decisions configuration is required when Decisions is enabled")
        raw_result = setup(
            layout,
            endpoint=agent_spec["endpoint"] if agent_spec else None,
            model=agent_spec["model"] if agent_spec else None,
            adapter=agent_spec["adapter"] if agent_spec else None,
            allow_cloud=agent_spec["allow_cloud"] if agent_spec else False,
            credential_env=agent_spec["credential_env"] if agent_spec else None,
            context_tokens=agent_spec.get("context_tokens") if agent_spec else None,
            reasoning_effort=agent_spec.get("reasoning_effort") if agent_spec else None,
            converse=topology.converse,
            agent=topology.agent,
            decisions=topology.decisions,
            converse_profile=converse_spec if topology.converse else None,
            decisions_profile=decisions_spec if topology.decisions else None,
            allow_existing=allow_existing,
        )

    if pending_env_ops:
        store = LocalCredentialsStore(env_path)
        for op_kind, op_args in pending_env_ops:
            if op_kind == "set":
                store.set_profile_key(
                    op_args["profile_id"],
                    op_args["api_key"],
                    name=op_args.get("name"),
                    base_url=op_args.get("base_url"),
                    selected_model=op_args.get("selected_model"),
                )
            elif op_kind == "remove":
                store.remove_profile_key(
                    op_args["profile_id"],
                    name=op_args.get("name"),
                    base_url=op_args.get("base_url"),
                )

    if voice_pipeline is not None and layout.config.exists():
        cfg_for_vp = read_json(layout.config)
        if isinstance(cfg_for_vp, dict):
            dist_map = cfg_for_vp.get("distribution")
            cfg_for_vp["distribution"] = {
                **(dist_map if isinstance(dist_map, dict) else {}),
                "voice_pipeline": voice_pipeline,
            }
            atomic_json(layout.config, cfg_for_vp)

    saved_cfg = read_json(layout.config) if layout.config.exists() else {}
    receipt = sanitize_completion_receipt(
        {
            **(raw_result if isinstance(raw_result, dict) else {}),
            **(saved_cfg if isinstance(saved_cfg, dict) else {}),
            "install": str(layout.install),
            "launcher": str(layout.bin / ("kinaiya.cmd" if IS_WINDOWS else "kinaiya")),
            "config": str(layout.config),
            "data": str(layout.data),
            "workspace": str(layout.workspace),
            "subsystems": {
                "agent": topology.agent,
                "converse": topology.converse,
                "decisions": topology.decisions,
            },
        }
    )
    return {"ok": True, "receipt": receipt}


def _action_probe_connection(payload: dict[str, Any], secrets_list: list[str]) -> dict[str, Any]:
    _ensure_fastapi_stub_if_absent()
    from services.distribution.connection_probe import probe_provider_connection

    layout = _parse_layout(payload["layout"]) if isinstance(payload.get("layout"), dict) else None
    if layout is not None:
        _verify_config_owner_only(layout)
    endpoint = str(payload.get("endpoint") or payload.get("base_url") or "")
    model = str(payload.get("model") or "")
    role = str(payload.get("role") or "agent")
    adapter_kind = payload.get("adapter_kind") or payload.get("adapter") or payload.get("kind")
    allow_cloud = bool(payload.get("allow_cloud", False))
    credential_env = payload.get("credential_env") or payload.get("api_key_env")
    profile_id = str(payload.get("profile_id") or "p01").strip().lower()
    explicit_key = payload.get("api_key")
    resolved_key = _resolve_saved_api_key(
        layout,
        explicit_api_key=explicit_key if isinstance(explicit_key, str) else None,
        credential_env=credential_env if isinstance(credential_env, str) else None,
        profile_id=profile_id,
    )
    if resolved_key:
        secrets_list.append(resolved_key)
    run_inference = bool(payload.get("run_inference_probe", False))
    probe = probe_provider_connection(
        endpoint=endpoint,
        model=model,
        role=role,
        adapter_kind=str(adapter_kind) if adapter_kind is not None else None,
        allow_cloud=allow_cloud,
        credential_env=str(credential_env) if credential_env else None,
        api_key=resolved_key or None,
        config_saved=True,
        skip_probe=False,
        run_inference_probe=run_inference,
    )
    return {"ok": True, "probe": probe.to_dict()}


def _action_issue_pairing(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    _ensure_fastapi_stub_if_absent()
    from services.common.owner_devices import OwnerDevices
    from services.distribution.start_supervisor import required_service_ports
    from services.settings.subsystems import CoreSubsystemUnavailable, effective_config

    layout = _parse_layout(payload.get("layout"))
    _verify_config_owner_only(layout)
    tokens_path = layout.data / "service-tokens.json"
    if not os.path.lexists(tokens_path):
        raise BridgeError(
            "Private service credentials are missing; run setup first", "tokens_missing"
        )
    if is_reparse_point(tokens_path) or not tokens_path.is_file():
        raise BridgeError("Unsafe service credential path", "security_boundary_error")
    if IS_WINDOWS:
        verify_owner_only(tokens_path, is_dir=False, label="service-tokens.json")

    session_port = 8760
    if os.path.lexists(layout.config):
        raw_cfg = read_json(layout.config)
        if not isinstance(raw_cfg, dict):
            raise InstallError("Malformed configuration; preserve files for recovery")
        try:
            eff_cfg = effective_config(raw_cfg, layout.data, layout.workspace)
            session_port = required_service_ports(eff_cfg)["session"]
        except (CoreSubsystemUnavailable, ValueError, OSError):
            raise InstallError("Core subsystem selection is invalid or unavailable") from None

    issued = OwnerDevices(layout.data).issue_code()
    return {
        "ok": True,
        "pairing_code": issued["pairing_code"],
        "expires_at": issued["expires_at"],
        "session_url": f"http://127.0.0.1:{session_port}",
    }


def _action_doctor(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    _ensure_fastapi_stub_if_absent()
    from services.distribution.doctor import run_doctor

    layout = _parse_layout(payload.get("layout"))
    _verify_config_owner_only(layout)
    probe_services = bool(payload.get("probe_services", True))
    report = run_doctor(layout, probe_services=probe_services)
    return {"ok": True, "report": report}


def _action_recover(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    from services.distribution.installation import verify_layout

    layout = _parse_layout(payload.get("layout"))
    if not os.path.lexists(layout.install / "layout.json") and not os.path.lexists(
        layout.install / "pending.json"
    ):
        verify_layout(layout, required=False)
        return {"ok": True, "result": {"action": "nothing_to_recover"}}
    result = recover(layout)
    return {"ok": True, "result": result}


def _action_rollback(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    layout = _parse_layout(payload.get("layout"))
    generation = payload.get("generation")
    if not isinstance(generation, str):
        raise BridgeError("rollback requires a generation string", "invalid_input")
    result = rollback(layout, generation)
    return {"ok": True, "result": result}


def _action_uninstall(payload: dict[str, Any], _secrets: list[str]) -> dict[str, Any]:
    layout = _parse_layout(payload.get("layout"))
    gen_root = layout.install / "generations"
    try:
        exe_path = Path(os.path.abspath(sys.executable))
        gen_abs = Path(os.path.abspath(gen_root))
        if IS_WINDOWS:
            exe_norm = Path(os.path.normcase(str(exe_path)))
            gen_norm = Path(os.path.normcase(str(gen_abs)))
            in_generations = exe_norm == gen_norm or exe_norm.is_relative_to(gen_norm)
        else:
            in_generations = exe_path == gen_abs or exe_path.is_relative_to(gen_abs)
    except (OSError, ValueError):
        in_generations = False
    if in_generations:
        raise BridgeError(
            "Refusing uninstall from inside managed generation Python; invoke with host Python",
            "self_uninstall_refused",
        )
    delete_data = bool(payload.get("delete_data", False))
    confirmation = payload.get("confirmation")
    result = uninstall(
        layout,
        delete_data=delete_data,
        confirmation=confirmation if isinstance(confirmation, str) else None,
    )
    return {"ok": True, "result": result}


_DISPATCH = {
    "preflight": _action_preflight,
    "stage_runtime": _action_stage_runtime,
    "load_defaults": _action_load_defaults,
    "discover_models": _action_discover_models,
    "commit_setup": _action_commit_setup,
    "probe_connection": _action_probe_connection,
    "issue_pairing": _action_issue_pairing,
    "doctor": _action_doctor,
    "recover": _action_recover,
    "rollback": _action_rollback,
    "uninstall": _action_uninstall,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--action")
    args, unknown = parser.parse_known_args(argv)
    if unknown or not args.action or args.action not in _DISPATCH:
        _write_json_stdout(
            {
                "ok": False,
                "error": f"Unsupported setup bridge action: {args.action!r}",
                "code": "unsupported_action",
            }
        )
        return 1

    secrets_list: list[str] = []
    try:
        payload = _read_stdin_json()
        _collect_secrets(payload, secrets_list)
        with redirect_stdout(io.StringIO()):
            result = _DISPATCH[args.action](payload, secrets_list)
        _write_json_stdout(result)
        return 0
    except BridgeError as exc:
        _write_json_stdout(
            {
                "ok": False,
                "error": _scrub(str(exc), secrets_list),
                "code": exc.code,
            }
        )
        return 1
    except ReleaseError as exc:
        _write_json_stdout(
            {
                "ok": False,
                "error": _scrub(str(exc), secrets_list),
                "code": exc.code,
            }
        )
        return 1
    except SecurityBoundaryError as exc:
        _write_json_stdout(
            {
                "ok": False,
                "error": _scrub(str(exc), secrets_list),
                "code": "security_boundary_error",
            }
        )
        return 1
    except (InstallError, ValueError, OSError) as exc:
        _write_json_stdout(
            {
                "ok": False,
                "error": _scrub(str(exc), secrets_list),
                "code": "install_error",
            }
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

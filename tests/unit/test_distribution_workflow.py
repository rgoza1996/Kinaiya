"""Security assertions for the non-publishing and privileged workflow boundary."""

import re
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/distribution.yml"


def workflow():
    return yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)


def test_distribution_defaults_to_manual_nonpublishing_validation():
    config = workflow()
    assert config["on"]["workflow_dispatch"]["inputs"]["dry_run"]["default"] == "true"
    assert config["on"]["workflow_dispatch"]["inputs"]["channel"]["default"] == "nightly"
    assert config["on"]["schedule"] == [{"cron": "0 0 * * *", "timezone": "America/Los_Angeles"}]
    assert "workflow_run" not in config["on"]
    publisher = config["jobs"]["publish"]
    assert "needs.prepare.outputs.dry_run == 'false'" in publisher["if"]
    assert "refs/heads/main" in publisher["if"]
    assert "release-{0}" in publisher["environment"]["name"]
    assert config["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert publisher["permissions"] == {
        "contents": "write",
        "attestations": "write",
        "id-token": "write",
        "actions": "read",
    }
    for job in config["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])


def test_mobile_jobs_keep_signing_material_inside_the_protected_environment():
    jobs = workflow()["jobs"]
    android, ios = jobs["mobile-android"], jobs["mobile-ios"]
    assert "release-{0}" in android["environment"]["name"]
    assert "needs.prepare.outputs.dry_run == 'false'" in android["if"]
    assert "refs/heads/main" in android["if"]
    assert android["permissions"] == {"contents": "read"}
    assert ios["permissions"] == {"contents": "read"}
    # Only the Android signing step sees secrets; iOS/build/prepare never do.
    for name, job in jobs.items():
        for step in job["steps"]:
            text = str(step)
            if "secrets." in text:
                assert name == "mobile-android" and step.get("id") == "apk", (name, step)
    signing = next(s for s in android["steps"] if s.get("id") == "apk")["run"]
    assert "KINAIYA_ANDROID_CERT_SHA256" in signing and "rm -f" in signing
    assert "built=false" in signing  # unconfigured signing publishes no APK
    assert set(jobs["publish"]["needs"]) == {"prepare", "build", "mobile-android", "mobile-ios"}
    names = [step.get("name", "") for step in jobs["publish"]["steps"]]
    assert names.index("Verify mobile candidates and add them to the bundle") < names.index(
        "Attest complete bundle"
    )


def test_draft_is_checked_before_publication_and_final_target_is_read_back():
    steps = workflow()["jobs"]["publish"]["steps"]
    names = [step.get("name", "") for step in steps]
    assert names.index("Attest complete bundle") < names.index("Stage draft release")
    assert names.index("Verify staged bytes and attestations") < names.index(
        "Publish complete release"
    )
    assert names.index("Publish complete release") < names.index("Read back published release")
    stage = steps[names.index("Stage draft release")]["run"]
    assert "--draft" in stage and '--target "$SOURCE_SHA"' in stage
    assert "--clobber" not in stage
    verify = steps[names.index("Verify staged bytes and attestations")]["run"]
    assert "gh release download" in verify and "--validate" in verify
    assert "gh attestation verify" in verify and "--cert-identity" in verify
    assert "--deny-self-hosted-runners" in verify
    assert "gh api" in steps[names.index("Read back published release")]["run"]


def test_distribution_windows_desktop_job_and_build_integration():
    config = workflow()
    jobs = config["jobs"]
    assert "windows-desktop" in jobs
    win_job = jobs["windows-desktop"]
    assert win_job["runs-on"] == "windows-latest"
    needs = win_job["needs"] if isinstance(win_job["needs"], list) else [win_job["needs"]]
    assert "prepare" in needs
    assert "needs.prepare.outputs.skip_unchanged != 'true'" in win_job["if"]
    assert win_job["permissions"] == {"contents": "read"}

    win_steps_text = "\n".join(str(step) for step in win_job["steps"])
    assert "secrets." not in win_steps_text
    assert "native/windows" in win_steps_text
    assert "ctest" in win_steps_text
    assert "flutter build windows --release" in win_steps_text
    assert "windows-desktop-" in win_steps_text

    ci_config = yaml.load(
        (Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    for wf_name, wf_cfg in (("distribution.yml", config), ("ci.yml", ci_config)):
        for job_name, job_cfg in wf_cfg["jobs"].items():
            for step in job_cfg.get("steps", []):
                if step.get("shell") == "pwsh":
                    assert "<<'" not in step.get("run", ""), (
                        f"Bash heredoc in pwsh step: {wf_name} {job_name} {step.get('name')}"
                    )

    build_job = jobs["build"]
    build_needs = (
        build_job["needs"] if isinstance(build_job["needs"], list) else [build_job["needs"]]
    )
    assert set(build_needs) >= {"prepare", "windows-desktop"}
    build_steps_text = "\n".join(str(step) for step in build_job["steps"])
    assert "secrets." not in build_steps_text
    assert "--windows-setup-exe" in build_steps_text
    assert "--windows-desktop-zip" in build_steps_text
    assert "--windows-source-sha" in build_steps_text
    assert "--validate" in build_steps_text


def test_ci_windows_job_builds_native_setup_before_pytest_and_qualification():
    ci_path = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
    ci_config = yaml.load(ci_path.read_text(), Loader=yaml.BaseLoader)
    win_job = ci_config["jobs"]["windows"]
    steps = win_job["steps"]
    for step in steps:
        if "uses" in step:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"])

    run_texts = [step.get("run", "") for step in steps]
    cmake_idx = next(
        (i for i, txt in enumerate(run_texts) if "native/windows" in txt and "ctest" in txt),
        None,
    )
    pytest_idx = next(
        (i for i, txt in enumerate(run_texts) if "pytest" in txt),
        None,
    )
    qualify_idx = next(
        (i for i, txt in enumerate(run_texts) if "scripts.qualify_windows_install" in txt),
        None,
    )
    assert cmake_idx is not None, "ci.yml windows job must build and test native/windows"
    assert pytest_idx is not None and cmake_idx < pytest_idx
    assert qualify_idx is not None and cmake_idx < qualify_idx

# Native Windows 11 installation, setup wizard, and recovery

This guide covers the **native Windows 11 (`x86_64`, Python `3.11–3.14`)** installation, Setup Wizard, Desktop Onboarding, and recovery architecture. The canonical Windows 11 user experience uses two unprivileged native `x86_64` executables—**`kinaiya-setup.exe`** and **`kinaiya_flutter.exe`**—while preserving `install.ps1` and `kinaiya.cmd` as automation, CI, and recovery backends. Linux (`install.sh`, `bwrap`/`seccomp-bpf`, and `kinaiya setup`) remains unchanged.

Releases remain experimental; `stable` requires an explicitly approved published release and refuses fallback to `main` or `nightly`. See [release policy](releases.md) for publication, manifest verification, and attestation gates.

## Host prerequisites

- **OS:** Windows 11 `x86_64` (`AMD64`), Home / Pro / Enterprise (`Build >= 22000`). **Zero Administrator privileges and zero Hyper-V are required**; `kinaiya-setup.exe`, `install.ps1`, and `services.distribution.installation` inspect the process token (`TokenElevation` and `CheckTokenMembership` against `S-1-5-32-544`) and **fail closed if elevated as Administrator**.
- **Runtime prerequisites to launch `kinaiya-setup.exe`:** **None.** `kinaiya-setup.exe` is a statically linked Win32 C++17 executable (`/MT`) with no VC++ redistributable, Python, or Flutter dependency required to open the GUI preflight and installer.
- **Python (for host runtime staging):** Official `python.org` Python **3.11–3.14** (`x86_64`/`AMD64`) with `venv` and `ensurepip`. Microsoft Store `*\WindowsApps\*` aliases and reparse-point AppExecAlias stubs are **rejected**. If missing, the Setup Preflight page provides an explicit `"Open official python.org download"` / `"Re-check"` action and never downloads unverified third-party binaries or mutates system packages.
- **Disk & network:** At least **1 GiB** free on the target drive, HTTPS access to `github.com` / `release-assets.githubusercontent.com` / `pypi.org`, and disjoint, reparse-point-free user directories.
- **Sandbox preflight (mandatory):** Both **Step A** (native Win32 AppContainer positive no-op + negative owner-only canary read + negative socket probe before download) and **Step B** (`python -m core.platform.win32_sandbox --preflight-probe` against unpacked source before committing `current.json`) must pass. Never disable isolation to install.

## Canonical GUI installation & Setup Wizard (`kinaiya-setup.exe`)

Download `kinaiya-<tag>-windows-x86_64-setup.exe` (`kinaiya-setup.exe`) from an official release and run it as a **standard unprivileged Windows user** (no UAC elevation):

1. **Welcome & Host Preflight:** Fails closed if elevated; checks Windows 11 (`Build >= 22000`, `x86_64`), qualified Python `3.11–3.14`, `>= 1 GiB` free disk, and runs the **Step A** Win32 AppContainer probe.
2. **Channel & Disjoint Directories:** Choose `Stable` (default; refuses fallback if no approved stable release is published) or `Nightly (Experimental)`, verify the resolved version/SHA, and confirm disjoint directories (`install`, `data`, `workspace`) plus the optional (unchecked by default) Desktop shortcut.
3. **Download, Verify & Single Authoritative Staging:** Streams `source.tar.gz` and `windows-x86_64-desktop.zip` (containing `kinaiya_flutter.exe`, `kinaiya-desktop.exe`, `flutter_windows.dll`, `data/`, and `release-identity.json`) into private staging, verifies exact sizes and streaming `BCrypt` SHA-256 against `release-manifest.json`, unpacks `source.tar.gz` through a bounded C++17 Gzip/USTAR extractor, executes **Step B** (`win32_sandbox --preflight-probe`), and delegates generation creation, hash-locked wheel installation, bounded `desktop.zip` extraction, `launch.cmd`, `receipt.json`, `kinaiya.cmd`, `install\kinaiya-setup.exe`, `bin\kinaiya-desktop.exe`, and atomic `current.json` commit to `services/distribution/setup_bridge.py --action stage_runtime` (`services/distribution/installation.py`). Registers per-user Start Menu shortcuts (`Kinaiya` -> `bin\kinaiya-desktop.exe`, `Kinaiya Setup & Maintenance` -> `install\kinaiya-setup.exe`) and `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\Kinaiya` (zero `HKLM` writes), tracked via `install\shell-integration.json`.
4. **Topology Selection:** Select **Both Agent & Converse (Recommended)** (`all`), **Agent only** (`agent`), **Converse only** (`converse-decisions`), or advanced topologies (`agent-decisions`, `decisions`, `core`).
5. **Agent Provider, Credentials & Model Selection** (when `agent` is enabled): Select a preset (`LM Studio (Local)` or `Meta / Muse Cloud`), saved profile, or custom OpenAI-compatible URL (Agent requires `lmstudio` or `meta`; generic `compatible` is rejected with an actionable message). Remote endpoints require explicit **Cloud Disclosure Consent** (`allow_cloud`). API keys entered in the masked password box are written to owner-only `providers.env` (`SE_DACL_PROTECTED`) or referenced by environment variable name—**never** stored in `config.json` or passed on `argv` (delivered to `setup_bridge.py` strictly over an anonymous `stdin` pipe). Optional **Discover Models (`GET /models`)** populates available model IDs.
6. **Converse & Decisions Configuration** (when enabled): Configure Converse (`lmstudio`/`compatible`/`meta`) and Decisions (`compatible`/`laya`/`native_d1`/`meta`) endpoints, models, and disclosure independently.
7. **Review, Optional Connection Check & Launch:** Commits `config.json` and owner-only `service-tokens.json` via `setup_bridge.py` (`ready: false`, `provider_connection: "not_checked"` by default), offers opt-in `GET /models` metadata check or separate explicit 1-token inference probe, and launches **`kinaiya_flutter.exe`**.

## Desktop client & User Onboarding (`kinaiya_flutter.exe`)

Launching **Kinaiya** from the Start Menu runs the generation-independent GUI stub `%LOCALAPPDATA%\Kinaiya\bin\kinaiya-desktop.exe`, which resolves `current.json` + `receipt.json` (with non-reparse and owner checks) and spawns `generations\<32-hex>\desktop\kinaiya_flutter.exe` with no console flash:

- **Automatic Local Host Supervision (`dev.kinaiya/host_bridge_v1`):** If local ports (`8760` + configured subsystem ports) already belong to a healthy Kinaiya host, `kinaiya_flutter.exe` attaches read-only without spawning duplicates or killing external processes on exit. Otherwise it launches `serve host` inside a Win32 `SupervisorJob` (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`) and shuts down cleanly with `CTRL_BREAK_EVENT`.
- **Zero-CLI DPAPI Pairing:** In trusted C++, `KinaiyaHostBridge` verifies loopback `session_url` and `GET /health` (`service == "session"`), reads the `owner` token from verified owner-only `service-tokens.json`, redeems a revocable pairing (`POST /v1/owner/pairings` + `POST /v1/owner/pairings/redeem`), stores the DPAPI-encrypted device credential via `KinaiyaDeviceCredentialStore`, and scrubs `owner` from memory with `SecureZeroMemory`.
- **Guided First-Run Onboarding (`OnboardingFlow`):** On first desktop launch (until `%LOCALAPPDATA%\Kinaiya\app\desktop-onboarding.json` records `"completed": true`), walks through:
  1. **Host & Workspace:** Topology status, workspace path, and local pairing state.
  2. **Providers & Readiness:** Configured models, truthful readiness badge (`Configured (not tested)` / `Metadata verified` / `Inference verified`), disclosure scope, and links to Options.
  3. **Character, Motion & Audio Devices:** Motion/Converse visibility preferences and Windows WASAPI device selection/user-triggered mic level check (never auto-arming the microphone).
  4. **Ready:** Enters Home / Agent Workspace (re-openable anytime from Options).

## Scriptable `kinaiya-setup.exe` & preserved CLI backend (`install.ps1` / `kinaiya.cmd`)

`kinaiya-setup.exe` also supports deterministic headless/maintenance flags (used for scripting, maintenance, and CI qualification):

```powershell
# Preflight & read-only plan (creates no install/cache state):
.\kinaiya-setup.exe --check --channel nightly --json
.\kinaiya-setup.exe --plan --channel nightly --json

# Offline bundle install without launching the GUI wizard or mutating Start Menu/HKCU:
.\kinaiya-setup.exe --bundle C:\path\to\bundle --channel nightly --yes --no-wizard --no-shell-integration --json

# Maintenance, diagnostics, recovery, rollback, and uninstall:
"%LOCALAPPDATA%\Kinaiya\install\kinaiya-setup.exe" --doctor --json
"%LOCALAPPDATA%\Kinaiya\install\kinaiya-setup.exe" --update --yes --channel nightly
"%LOCALAPPDATA%\Kinaiya\install\kinaiya-setup.exe" --recover --yes
"%LOCALAPPDATA%\Kinaiya\install\kinaiya-setup.exe" --rollback EXACT_32_HEX_GENERATION_ID --yes
"%LOCALAPPDATA%\Kinaiya\install\kinaiya-setup.exe" --uninstall --yes
```

`install.ps1` and `%LOCALAPPDATA%\Kinaiya\bin\kinaiya.cmd` remain **preserved underneath** as headless automation, CI, and CLI recovery backends (interactive `install.ps1` runs emit a non-blocking note directing end users to `kinaiya-setup.exe`):

```powershell
# Preserved PowerShell bootstrap (standard unprivileged PowerShell 5.1+/7+):
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Channel nightly -Plan
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Channel nightly -Yes -NoSetup

# Preserved CLI shim commands:
kinaiya.cmd setup
kinaiya.cmd start
kinaiya.cmd doctor
kinaiya.cmd update --plan --channel nightly
kinaiya.cmd update --yes --channel nightly
kinaiya.cmd recover --yes
kinaiya.cmd rollback --generation EXACT_32_HEX_GENERATION_ID --yes
kinaiya.cmd uninstall --yes
```

## Default Windows 11 layout & shell integration

| Purpose | Default Path |
| --- | --- |
| Trusted code, `generations\<id>\`, `current.json`, `runtime.lock`, `kinaiya-setup.exe`, `shell-integration.json` | `%LOCALAPPDATA%\Kinaiya\install` |
| Active desktop binary (`kinaiya_flutter.exe`, `flutter_windows.dll`, `data\`) | `%LOCALAPPDATA%\Kinaiya\install\generations\<32-hex>\desktop` |
| Private data, `service-tokens.json`, `providers.env`, SQLite journals | `%LOCALAPPDATA%\Kinaiya\data` |
| Configuration (`config.json`, `install-root.json`) | `%LOCALAPPDATA%\Kinaiya\config\config.json` |
| Desktop client private state (DPAPI `device_credential.bin`, `presentation_preferences.json`, `desktop-onboarding.json`) | `%LOCALAPPDATA%\Kinaiya\app` |
| Downloads and install log (`install.log`) | `%LOCALAPPDATA%\Kinaiya\cache` |
| Stable GUI launcher (`kinaiya-desktop.exe`) & CLI shim (`kinaiya.cmd`) | `%LOCALAPPDATA%\Kinaiya\bin` |
| Authorized Agent workspace | `%USERPROFILE%\Kinaiya Workspace` |
| Per-user Start Menu & Uninstall registration | `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Kinaiya*.lnk` & `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\Kinaiya` |

- **No symlink privilege required:** Windows does not require Developer Mode or Administrator symlink privileges. The active generation pointer is an atomic owner-only JSON file `%LOCALAPPDATA%\Kinaiya\install\current.json` (`{"generation": "<32-hex>", "schema_version": 1}`), resolved uniformly by `services.distribution.installation.active_generation_dir(layout)` and `bin\kinaiya-desktop.exe`.
- **Per-generation runtime & shims:** Each generation has an isolated venv at `generations\<id>\runtime\Scripts\python.exe` (populated from `requirements-runtime.lock` using `--require-hashes --only-binary=:all:`), a per-generation `launch.cmd` whose SHA-256 is recorded in `receipt.json` (alongside optional `desktop_inventory` and `setup_sha256`), and deterministic `bin\kinaiya-desktop.exe` / `bin\kinaiya.cmd` launchers.
- **Self-locking prevention on uninstall:** Placing `kinaiya-setup.exe` outside `generations\` prevents image-lock collisions during updates and rollbacks. During `--uninstall` / `--uninstall-ui`, `kinaiya-setup.exe` copies itself to an owner-only temporary binary in `%LOCALAPPDATA%\Temp` and re-execs to cleanly delete `install\kinaiya-setup.exe`.
- **Protected roots:** Drive roots (`C:\`, ...), `%SystemRoot%`, `%ProgramFiles%`, `%ProgramFiles(x86)%`, `%ProgramData%`, `%USERPROFILE%` itself, and any symlink/junction/reparse-point paths are refused.

## Windows 11 isolation model & security boundaries

Kinaiya's Windows 11 sandbox (`core/platform/win32_sandbox.py`) enforces OS isolation without Administrator elevation or Hyper-V using four kernel-enforced controls:

1. **AppContainer Isolation:**
   - `Kinaiya.PureSandbox.<id>` enforces a zero-capability AppContainer (`ALL_APPLICATION_PACKAGES_POLICY_BLOCK` is omitted due to Windows 11 SxS `csrss.exe` manifest activation context failure `0xC0000022`) + `SE_DACL_PROTECTED` owner-only private ACLs (zero `ALL APPLICATION PACKAGES` grants, zero workspace grants) for pure extension/plugin runners.
   - `Kinaiya.WorkspaceRO.<id>` and `Kinaiya.WorkspaceRW.<id>` (AppContainer with `[]` capabilities when `network=False`, or `[INTERNET_CLIENT]` only when `network=True`, plus verified absence of loopback exemptions protecting `:8760-:8764`) for Agent shell and local stdio MCP.
2. **Win32 Job Objects:** `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, memory/CPU limits, `JOB_OBJECT_UILIMIT_ALL`, and `JOB_OBJECT_LIMIT_ACTIVE_PROCESS=1` on `Kinaiya.PureSandbox.<id>` to block child process creation in-kernel (instead of `PROC_THREAD_ATTRIBUTE_CHILD_PROCESS_POLICY`, which fails process initialization with `0xC0000142` when combined with `SECURITY_CAPABILITIES` on Windows 11).
3. **Win32 Process Mitigation Policies:** `EXTENSION_POINT_DISABLE` and `FONT_DISABLE` for all sandboxed profiles, plus `WIN32K_SYSTEM_CALL_DISABLE` for pure runners.
4. **Owner-hardened NTFS DACLs (`SE_DACL_PROTECTED`):** Private credential, setup, and desktop state files (`service-tokens.json`, `providers.env`, SQLite vault, `config.json`, `install-root.json`, `current.json`, `desktop-onboarding.json`, `device_credential.bin`, `presentation_preferences.json`) grant access exclusively to the current user SID with `FILE_FLAG_OPEN_REPARSE_POINT` / `nNumberOfLinks == 1` checks, inheritance disabled, and zero `Users`, `Everyone`, `ALL APPLICATION PACKAGES`, or `ALL RESTRICTED APPLICATION PACKAGES` ACEs.

> [!IMPORTANT]
> **Explicit boundary difference vs. Linux:** Windows 11 AppContainer/LPAC + Job Objects + Process Mitigations + NTFS ACLs do **not** provide Linux `mount-ns` per-process filesystem path virtualization (sandboxed tools see real host paths governed by NTFS ACLs rather than a virtualized `/workspace` mount) or Linux `seccomp-bpf` arbitrary syscall filtering. See [the threat model](security/threat-model.md) for the full security boundary.

- **Agent shell selection:** Inside the Windows 11 Agent sandbox, Kinaiya prefers **PowerShell 7 (`pwsh.exe`)** when installed outside the workspace and without reparse-point aliases, and falls back explicitly to built-in **Windows PowerShell (`%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -NonInteractive`)**. `run_program` executes native `python.exe` against `FILE_SHARE_READ`-only pinned temporary snapshots.
- **Rollback & uninstall guarantees:** Like Linux, `rollback` restores **code and runtime generations only** and never rolls back SQLite journals or configuration. Default `uninstall` retains `data`, `config`, `cache`, and `%USERPROFILE%\Kinaiya Workspace` (removing `data`/`config`/`cache` requires explicit `--delete-data --confirm-data-deletion DELETE`, and `%USERPROFILE%\Kinaiya Workspace` is never deleted).

## Local source qualification smoke

To run the local Windows lifecycle qualification against unqualified fixtures built from the current Git commit (requires network for PyPI hash-locked wheel installation):

```powershell
# Build kinaiya-setup.exe and run full qualification (install.ps1 + kinaiya-setup.exe + setup_bridge):
python -m scripts.qualify_windows_install --root "$env:TEMP\kinaiya-qualify-win" --evidence "$env:TEMP\windows-install-evidence.json" --build-setup

# Or pass a prebuilt kinaiya-setup.exe (or set KINAIYA_SETUP_EXE):
python -m scripts.qualify_windows_install --root "$env:TEMP\kinaiya-qualify-win" --evidence "$env:TEMP\windows-install-evidence.json" --setup-exe .\build-win-setup\Release\kinaiya-setup.exe --require-native-setup
```

# Kinaiya implementation and acceptance ledger

**Current snapshot date:** November 3, 2026, America/Los_Angeles.<br>
**Current merged `main` cutoff:** [`62ce2d8c3507d6eabcdcc7842e02226cbcf57dcb`](https://github.com/rgoza1996/Kinaiya/commit/62ce2d8c3507d6eabcdcc7842e02226cbcf57dcb) (including [PR #374](https://github.com/rgoza1996/Kinaiya/pull/374) merged at [`0d64cb1498c3a41eb817669f1bb718593d223dca`](https://github.com/rgoza1996/Kinaiya/commit/0d64cb1498c3a41eb817669f1bb718593d223dca) with exact `main`-push [CI run `41625037919`](https://github.com/rgoza1996/Kinaiya/actions/runs/41625037919) passing all 5 jobs, plus subsequent merges of [PR #361](https://github.com/rgoza1996/Kinaiya/pull/361), [PR #362](https://github.com/rgoza1996/Kinaiya/pull/362), [PR #373](https://github.com/rgoza1996/Kinaiya/pull/373), [PR #368](https://github.com/rgoza1996/Kinaiya/pull/368), [PR #366](https://github.com/rgoza1996/Kinaiya/pull/366), and [PR #365](https://github.com/rgoza1996/Kinaiya/pull/365) into `62ce2d8`; earlier `main` checkpoint [`0db7b8044fed6879c3bdc0da63da05e9d4d49a57`](https://github.com/rgoza1996/Kinaiya/commit/0db7b8044fed6879c3bdc0da63da05e9d4d49a57) merged [PR #315](https://github.com/rgoza1996/Kinaiya/pull/315), whose PR head [`18c9185c8b7e07a66e418250ae32ea500df8e50e`](https://github.com/rgoza1996/Kinaiya/commit/18c9185c8b7e07a66e418250ae32ea500df8e50e) passed [CI run `41564065620`](https://github.com/rgoza1996/Kinaiya/actions/runs/41564065620); an ancestor or prior checkpoint's CI run qualifies only that tested commit, not a later `main` merge).<br>
**Specification:** [Roadmap 0.3.2](../Roadmap.md) and [clarification.md](../clarification.md).<br>
**Original historical baseline cutoff:** October 30, 2026, [`f92f6d10aa136a5d27a6d4b41af4389ece3ac828`](https://github.com/rgoza1996/Kinaiya/commit/f92f6d10aa136a5d27a6d4b41af4389ece3ac828), tree `1d6b27a87aa80dc992da7fa4c4fa2ac53bf95f41` ([#161](https://github.com/rgoza1996/Kinaiya/issues/161)); updated ledger reconciliation tracked by [#341](https://github.com/rgoza1996/Kinaiya/issues/341).

The owner requested reconciliation before further feature work. Inputs were the implementation discussion and **Set up local Penpot for Kinaiya** design discussion through October 30, the merged source/ADRs, retained synthetic research evidence, and GitHub tracking. This records product decisions without copying private conversation contents, credentials or live user data. A design-chat assertion or assistant completion message is not independently sufficient implementation evidence.

**Implemented** means the cited bounded behavior exists and has the stated verification. **Experimental** retains research, environment or reliability limits. **Unverified** identifies an acceptance gate without sufficient evidence. **Planned** identifies work without a qualified implementation. A milestone can contain all four. Open parent issues are not closed by this ledger; stale “queued” descriptions do not erase merged work. No percentage-complete or production-readiness claim is made.

## Current merged snapshot (November 3, 2026 — `62ce2d8c3507d6eabcdcc7842e02226cbcf57dcb`)

This section separates current merged `main` state (`62ce2d8c3507d6eabcdcc7842e02226cbcf57dcb`) from open branch work, remaining platform gaps, model/hardware observations, and the historical checkpoints below (including the earlier November 3 `0db7b8044fed6879c3bdc0da63da05e9d4d49a57` merge of PR #315) ([#341](https://github.com/rgoza1996/Kinaiya/issues/341)).

### Local Working-Tree Addition: Windows 11 Native Setup, Desktop Onboarding & Phase 1–3 Scope

In the current local working tree (not yet merged to `main`), the Windows 11 (`Build >= 22000`, `x86_64`, Python `3.11–3.14`) port spans Phase 1 host/sandbox isolation (`core/platform/`, Win32 AppContainer/LPAC + Job Objects + Process Mitigations + `SE_DACL_PROTECTED` owner-only NTFS ACLs), Phase 2 local resource/media job containment, Phase 3 Windows Flutter C++ runner plugins (DPAPI device credentials, atomic presentation storage, WASAPI audio engine, and `KinaiyaHostBridgePlugin` / `dev.kinaiya/host_bridge_v1`), and native executable-based installation, setup wizard, and user onboarding:

- **Native executables & desktop onboarding (local working tree):**
  - `kinaiya-setup.exe` (`native/windows/`, published asset `kinaiya-<tag>-windows-x86_64-setup.exe`) and generation-independent `bin\kinaiya-desktop.exe` GUI stub provide unprivileged Win32 C++17 installation, fail-closed elevation refusal, Step A/Step B AppContainer preflight probes, bounded bootstrap extraction, `services/distribution/setup_bridge.py` backend integration (single authoritative staging in `services/distribution/installation.py`, stdin-only secret transfer to `SE_DACL_PROTECTED` `providers.env`, topology/provider/model configuration), per-user Start Menu `.lnk` + `HKCU\...\Uninstall\Kinaiya` registration (`shell-integration.json` tracking), and maintenance/doctor/recover/rollback/uninstall flows.
  - `kinaiya_flutter.exe` (published asset `kinaiya-<tag>-windows-x86_64-desktop.zip`) adds `KinaiyaHostBridgePlugin` (read-only attach or `SupervisorJob`-managed `serve host` with `CTRL_BREAK_EVENT` shutdown, zero-CLI loopback DPAPI pairing from `service-tokens.json`) and first-run `OnboardingFlow` (`app\desktop-onboarding.json`).
  - `install.ps1` and `kinaiya.cmd` are preserved as headless automation, CI, and CLI recovery backends; Linux (`install.sh`, `bwrap`/`seccomp-bpf`, and `kinaiya setup`) is unchanged.
  - `.github/workflows/ci.yml`, `.github/workflows/distribution.yml` (`windows-desktop` job + `build` + `publish` attestation), `scripts/qualify_windows_install.py`, and [Windows 11 installation guide](windows-installation.md) integrate the native C++/Flutter/Python build and lifecycle qualification.
- **Explicit limits & remaining qualification:** On Windows 11, tool isolation uses **AppContainer/LPAC + Job Objects + Process Mitigations + owner-only NTFS ACLs** (Linux `mount-ns` and `seccomp-bpf` are absent), with PowerShell 7 (`pwsh.exe`) preferred and `powershell.exe -NoProfile -NonInteractive` as fail-closed fallback. Windows native executables are currently un-signed by an external Authenticode certificate (relying on GitHub HTTPS/TLS + SHA-256 + GitHub OIDC attestations). Live Windows release download/install on an unprivileged clean user machine, Windows Converse voice/audio latency, browser automation, and full merged `windows-latest` CI runs remain separate open qualification items.

### 1. Implemented and merged on `main`

- **Standing-work prerequisites, physical finalization transport, Agent claim retirement, and O(N) large-graph finalization:** Merged through [PR #271](https://github.com/rgoza1996/Kinaiya/pull/271), [PR #314](https://github.com/rgoza1996/Kinaiya/pull/314) (`d2bbd30a`, [CI439](https://github.com/rgoza1996/Kinaiya/actions/runs/41448966365) and [Linux lifecycle](https://github.com/rgoza1996/Kinaiya/actions/runs/41448966375)), [PR #315](https://github.com/rgoza1996/Kinaiya/pull/315) (merged at `0db7b8044fed6879c3bdc0da63da05e9d4d49a57`; PR head `18c9185c8b7e07a66e418250ae32ea500df8e50e` passed [CI run `41564065620`](https://github.com/rgoza1996/Kinaiya/actions/runs/41564065620)), and [PR #374](https://github.com/rgoza1996/Kinaiya/pull/374) ([#356](https://github.com/rgoza1996/Kinaiya/issues/356), merged at `0d64cb1498c3a41eb817669f1bb718593d223dca`, exact `main`-push [CI run `41625037919`](https://github.com/rgoza1996/Kinaiya/actions/runs/41625037919) passing all 5 jobs). Includes [ADR0107](adr/0107-standing-physical-finalization.md) (in-process physical producer), [ADR0108](adr/0108-standing-finalization-transport.md) (scoped finalization/lookup transport), [ADR0109](adr/0109-agent-claim-retirement.md) (current-process Agent claim owner and automatic Resources finalizer), single-pass Resource field-graph reconstruction ([evidence](../evaluation/evidence/resource-finalization-graph-walk-2026-11-02.json)), pre-validated reply/context encoding ([evidence](../evaluation/evidence/resource-finalization-context-construction-2026-11-02.json)), and single-pass standing validation / row-encoding reuse eliminating the exponential nested revalidation timeout under the 8-second large-graph deadline. *Supersedes the "PR315 remains draft/unmerged" and "branch work" labels in the November 1–2 historical checkpoints below.*
- **November 3 UI, Converse, Decisions, and distribution merges into `62ce2d8` (with tracked review follow-ups):**
  - [PR #361](https://github.com/rgoza1996/Kinaiya/pull/361) (`d8b8187`, [#349](https://github.com/rgoza1996/Kinaiya/issues/349), [#350](https://github.com/rgoza1996/Kinaiya/issues/350), [#351](https://github.com/rgoza1996/Kinaiya/issues/351)): Converse quick model picker, mascot setup bubbles restoration, and Home action panel resize.
  - [PR #362](https://github.com/rgoza1996/Kinaiya/pull/362) (`599a858`, [#353](https://github.com/rgoza1996/Kinaiya/issues/353)): recoverable Converse visibility from Home notice, narrow bubble field, and Options.
  - [PR #373](https://github.com/rgoza1996/Kinaiya/pull/373) (`3200999`, [#340](https://github.com/rgoza1996/Kinaiya/issues/340)): Converse TTS interruption recovery from positive settlement proof (reopened in [#340](https://github.com/rgoza1996/Kinaiya/issues/340) for review follow-ups on provider-matched settlement proof and `stop_speaking` reconciliation).
  - [PR #368](https://github.com/rgoza1996/Kinaiya/pull/368) (`dceee94`, [#335](https://github.com/rgoza1996/Kinaiya/issues/335)): Agent-compatible measured adapter selection in `kinaiya setup` (reopened in [#335](https://github.com/rgoza1996/Kinaiya/issues/335) for review follow-ups on cloud consent separation and CLI `--non-interactive` prevalidation).
  - [PR #366](https://github.com/rgoza1996/Kinaiya/pull/366) (`938b13c`, [#337](https://github.com/rgoza1996/Kinaiya/issues/337)): streaming window cache reuse bound to admissible input (reopened in [#337](https://github.com/rgoza1996/Kinaiya/issues/337) for review follow-ups on post-truncation projection and leased model pin).
  - [PR #365](https://github.com/rgoza1996/Kinaiya/pull/365) (`62ce2d8`, [#338](https://github.com/rgoza1996/Kinaiya/issues/338)): finalized classification refusal persistence and bounded retry (follow-up [#371](https://github.com/rgoza1996/Kinaiya/issues/371) open for HTTP journal transport attempt-count recovery and retry exhaustion).
- **Converse handoff visibility, Options progressive disclosure, and Penpot synchronization:** Merged on `main` through [PR #329](https://github.com/rgoza1996/Kinaiya/pull/329)–[PR #334](https://github.com/rgoza1996/Kinaiya/pull/334) and [PR #343](https://github.com/rgoza1996/Kinaiya/pull/343)–[PR #348](https://github.com/rgoza1996/Kinaiya/pull/348) (`d2ba27a..939ad7e`), covering model-role plain-language status ([#302](https://github.com/rgoza1996/Kinaiya/issues/302)), semantic non-color state labels ([#306](https://github.com/rgoza1996/Kinaiya/issues/306)), progressive disclosure of connection/protocol details ([#303](https://github.com/rgoza1996/Kinaiya/issues/303)), causal Agent handoff status/task links/progress/microfeedback in Converse ([#295](https://github.com/rgoza1996/Kinaiya/issues/295)–[#298](https://github.com/rgoza1996/Kinaiya/issues/298)), visual grouping of model/voice fields ([#304](https://github.com/rgoza1996/Kinaiya/issues/304)), truthful Connect/Save confirmation ([#307](https://github.com/rgoza1996/Kinaiya/issues/307)), unified primary action states ([#308](https://github.com/rgoza1996/Kinaiya/issues/308)), Penpot master text-layer synchronization ([#286](https://github.com/rgoza1996/Kinaiya/issues/286)), and the synthetic Converse-to-Agent handoff and evidence inspection journey test ([#310](https://github.com/rgoza1996/Kinaiya/issues/310)).
- **Previously merged Options, Agent, Decisions, and distribution slices:** Native `d1` text Decisions adapter ([ADR0106](adr/0106-native-d1-decisions.md)), Agent operating modes ([ADR0105](adr/0105-agent-operating-modes.md), [PR #227](https://github.com/rgoza1996/Kinaiya/pull/227)), bound model/execution settings writes ([ADR0088](adr/0088-bound-model-settings-writes.md), [PR #214](https://github.com/rgoza1996/Kinaiya/pull/214); [ADR0090](adr/0090-bound-execution-settings-writes.md), [PR #216](https://github.com/rgoza1996/Kinaiya/pull/216)), Agent catalog model selection ([ADR0089](adr/0089-agent-catalog-models.md)), Converse text model settings ([ADR0091](adr/0091-converse-text-model-settings.md)), approval expiry/renewal ([ADR0092](adr/0092-approval-expiry-renewal.md)), Converse note editor & provider catalog ([ADR0085](adr/0085-converse-note-editor.md), [ADR0086](adr/0086-owner-provider-catalog.md)), and deterministic Converse recovery ([PR #248](https://github.com/rgoza1996/Kinaiya/pull/248)). *Supersedes the "in-progress/under static review" notes in the October 31 addendum below.*

### 2. Open/unmerged branch work (not counted as delivered on `main`)

- **Multimodal intake, private spool, timed decoder child, and local `llama.cpp` media adapters** ([#204](https://github.com/rgoza1996/Kinaiya/issues/204), [#357](https://github.com/rgoza1996/Kinaiya/issues/357)):
  - Draft [PR #355](https://github.com/rgoza1996/Kinaiya/pull/355) (`codex/204-media-integration`) and integration base `codex/204-media-bootstrap` (`33964f3`).
  - [PR #364](https://github.com/rgoza1996/Kinaiya/pull/364) and [PR #377](https://github.com/rgoza1996/Kinaiya/pull/377) (`gemini/358-media-decoder-wire` -> `codex/204-media-integration`, [#358](https://github.com/rgoza1996/Kinaiya/issues/358)): closed `u32be_json_then_body` frame codec in `services/common/media_decoder_wire.py` and unit tests in `tests/unit/test_media_decoder_wire.py` (merged into `codex/204-media-integration`, not `main`); executable PyAV decoding and runtime qualification remain pending.
  - [PR #375](https://github.com/rgoza1996/Kinaiya/pull/375) (`gemini/359-llama-media-transport` -> `codex/204-media-bootstrap`, [#359](https://github.com/rgoza1996/Kinaiya/issues/359)): pinned `llama.cpp` (`ddf48f85c933c1f438212a02eb21e7b001d2d37d`) Converse/Decisions media transport (`packages/providers/llama_media.py`) and pure direct-media classifier (`services/decisions/media_classifier.py`).
- **Open November 4 demo and post-review follow-up PRs/branches** ([#357](https://github.com/rgoza1996/Kinaiya/issues/357)):
  - [PR #360](https://github.com/rgoza1996/Kinaiya/pull/360) (`gemini/354-connection-validation-modal` -> `main`, [#354](https://github.com/rgoza1996/Kinaiya/issues/354)): connection validation error clarity and modal alert on Connect failure.
  - [PR #363](https://github.com/rgoza1996/Kinaiya/pull/363) (`gemini/352-custom-openai-compatible-providers` -> `main`, [#352](https://github.com/rgoza1996/Kinaiya/issues/352)): `.env`-backed custom OpenAI-compatible provider profiles with custom endpoint paths and Penpot `r56`.
  - [PR #367](https://github.com/rgoza1996/Kinaiya/pull/367) (`gemini/339-decisions-task-descriptions` -> `main`, [#339](https://github.com/rgoza1996/Kinaiya/issues/339)): disclosure-safe task descriptions in Decisions routing prompts.
  - Reopened/follow-up branches for [#335](https://github.com/rgoza1996/Kinaiya/issues/335), [#337](https://github.com/rgoza1996/Kinaiya/issues/337), [#340](https://github.com/rgoza1996/Kinaiya/issues/340), and [#371](https://github.com/rgoza1996/Kinaiya/issues/371).
  - Draft [PR #285](https://github.com/rgoza1996/Kinaiya/pull/285) (`codex/259-handoff-timeout-observation` -> `codex/228-standing-work`).

### 3. Remaining platform implementation and recovery gaps

- **Standing responsibilities and proactive inbox** ([#228](https://github.com/rgoza1996/Kinaiya/issues/228), [#239](https://github.com/rgoza1996/Kinaiya/issues/239), [#10](https://github.com/rgoza1996/Kinaiya/issues/10)): Native Task settlement, claim/reservation and active-slot release, recurrence scheduling, durable inbox, attention policy/quiet hours, and embedded owner editor remain unimplemented on `main`.
- **End-to-end multimodal runtime and AT64–AT66** ([#204](https://github.com/rgoza1996/Kinaiya/issues/204), [#357](https://github.com/rgoza1996/Kinaiya/issues/357)): Full Session/Converse/Decisions/Agent media pipeline integration, live camera/microphone capture, optional Omni native speech output, and duplex/non-duplex acceptance remain open.
- **Full Options, mobile call media, and clean-machine distribution** ([#208](https://github.com/rgoza1996/Kinaiya/issues/208), [#11](https://github.com/rgoza1996/Kinaiya/issues/11), [#125](https://github.com/rgoza1996/Kinaiya/issues/125), [#260](https://github.com/rgoza1996/Kinaiya/issues/260), [#13](https://github.com/rgoza1996/Kinaiya/issues/13)): Cross-role ordered provider fallback, remaining Options groups, Telecom/CallKit/duplex mobile call media, and clean-machine model/hardware installer qualification remain open.

### 4. Platform correctness vs. model-quality and hardware observations

- **Platform boundary (Kinaiya responsibility):** Versioned contracts, service isolation, cryptographic action permits, disclosure scopes, complete input preservation, deterministic error/refusal handling, and cancellation/restart ownership are verified by controlled-response unit and integration suites.
- **Model-quality observations (model-dependent):** Converse local persona quality ([#97](https://github.com/rgoza1996/Kinaiya/issues/97)), Laya/`d1` multi-turn steering/new-task classification accuracy ([#49](https://github.com/rgoza1996/Kinaiya/issues/49), [#53](https://github.com/rgoza1996/Kinaiya/issues/53), [#168](https://github.com/rgoza1996/Kinaiya/issues/168)), Agent repository/UI task completion reliability ([#169](https://github.com/rgoza1996/Kinaiya/issues/169), [#186](https://github.com/rgoza1996/Kinaiya/issues/186)), M4 selector recall ([#6](https://github.com/rgoza1996/Kinaiya/issues/6)), and synthetic local `LFM3`/`d1`/`Gemma 4` modality smoke accuracy (`docs/evidence/multimodal-2026-10-31/`) measure specific models rather than harness correctness.
- **Hardware and physical-device qualification:** The 8 GB total GPU VRAM voice target ([#4](https://github.com/rgoza1996/Kinaiya/issues/4), [#9](https://github.com/rgoza1996/Kinaiya/issues/9)), physical microphone/speaker/camera latency and echo, and physical Android/iOS device call behavior remain unverified by CPU or synthetic tests.

### 5. Historical checkpoints and negative results (preserved below)

The sections below retain their original October 30 – November 2 dates, source commits, and negative/timeout observations (including [CI441](https://github.com/rgoza1996/Kinaiya/actions/runs/41464568709), [CI442](https://github.com/rgoza1996/Kinaiya/actions/runs/41478156959), [CI456](https://github.com/rgoza1996/Kinaiya/actions/runs/41491251237), and [CI497](https://github.com/rgoza1996/Kinaiya/actions/runs/41549775386) on earlier Python 3.12 large-graph finalization runs, tracked for causal timing reduction in [#356](https://github.com/rgoza1996/Kinaiya/issues/356) / [PR #374](https://github.com/rgoza1996/Kinaiya/pull/374)). Where an older entry states that PR #271, PR #314, PR #315, or an Options slice was draft or unmerged at that date, refer to **§1 Implemented and merged on `main`** above for its current merged status.

## November 2 merged prerequisites and Agent retirement (historical checkpoint)

The subsequent [reply/context construction qualification](../evaluation/evidence/resource-finalization-context-construction-2026-11-02.json)
records clean source `7dd787c`: all 251 checks pass with zero failures, errors or
skips and all 1,520 tracked inputs, HEAD and runner stable. The API encodes fresh
fully validated replies without rebuilding them again; an argument passed to an
owner callback still receives public validation. The legacy owner's private
context precomputation hashes the actual complete graph immediately before the
unchanged constructor rebuilds and checks every child and semantic join. Public
validators, fresh history/pre-commit audits, native guards and cleanup ownership
remain. All 192 schemas, 336 old test paths and seven lockfiles are unchanged.
Independent source and raw-evidence reviews pass within that bounded scope.
Whole-repository Ruff/format and explicit isolated contract export pass. The
separate native-v2 context change is excluded from this publication.

[CI497](https://github.com/rgoza1996/Kinaiya/actions/runs/41549775386) on earlier
`8c060bb` passed Python 3.11 (10,981 plus export/audit), Flutter, Android and iOS.
Python 3.12 passed 10,980 and failed the unchanged large-graph finalization case
at its outer eight-second deadline; its export/audit steps did not run. Both
Python logs confirm checkout `c6822ee`, whose tree exactly matches `8c060bb`.
The report wrapper result was observed while outer call/finalizer/native HTTP
and thread work remained pending. This does not identify deadline-relative
completion or a cause. Earlier red runs remain recorded below. PR315 remains
draft/unmerged pending changed-source CI; no rerun or assertion/deadline waiver.
These local passes establish neither a causal timing repair nor H64, model,
live-device or demonstration readiness.

The subsequent [Resource graph-walk qualification](../evaluation/evidence/resource-finalization-graph-walk-2026-11-02.json)
records clean source `970752b`: all 251 checks pass (63 Resource contract cases
plus the 188 affected regressions), with all 1,519 tracked inputs and HEAD stable.
The checked field-reconstruction entry scans the full graph once; recursive
frames retain exact shape/type/scalar checks. Constructors, public validators,
complete encodings, caps, native observations and transaction guards remain.
Independent source and raw-evidence reviews found no issues. All 192 old schemas
and 336 old test paths remain unchanged. The normal merge includes main
`939ad7e`'s Dart/Penpot changes; the Python checks do not qualify those UI changes.

[CI456](https://github.com/rgoza1996/Kinaiya/actions/runs/41491251237) on earlier
`ac280b0` passed Python 3.11 (10,981 tests plus export/audit), Flutter/web,
Android and both unsigned iOS simulator builds. Python 3.12 passed 10,979 and
failed the same two unchanged eight-second finalization cases; export/audit did
not run. The reserved-lease finalizer was done at its post-timeout snapshot;
the large-graph native report remained pending. Neither observation establishes
deadline-relative completion or the underlying cause. Freshly recovered raw CI
evidence is distinguished from unavailable earlier ignored receipts. PR315
remains draft/unmerged and requires fresh changed-source CI; local passes do
not establish a causal timing repair. No deadline/assertion waiver or CI rerun.

The subsequent [fresh native-graph reuse](../evaluation/evidence/native-report-fresh-reuse-2026-11-02.json)
qualifies source `5bae42ea` with all 188 affected regressions passing unchanged
tests/deadlines. Only same-call repeated validation of fresh private graphs is
removed; complete constructors, canonical graph walks, fresh observations and
pre-commit/cleanup guards remain. Independent source and artifact reviews pass.
This remains a local gate: PR315 is draft/unmerged and needs changed-head CI.

[CI442](https://github.com/rgoza1996/Kinaiya/actions/runs/41478156959) for earlier
`102913a7` is terminal: Python 3.11 passed 10,981 plus export/audit; Python 3.12
passed 10,979 but failed the same two unchanged eight-second finalization cases,
with export/audit skipped. Flutter/web and Android passed. iOS never acquired a
hosted runner and was cancelled before any step. No rerun, assertion/deadline
waiver or causal timing-fix claim follows from the later local passes.

While this correction was qualified, main advanced to `19b8363` with six UI
increments. Normal merge `1f4623e` preserves all 12 newer Dart app/test files
exactly, while qualified Python/runtime/test/schema inputs remain unchanged.
The combined publication still requires its own complete CI gate; the 188 local
Python checks do not qualify the newly integrated Flutter behavior.

[PR314](https://github.com/rgoza1996/Kinaiya/pull/314) merged the reviewed
standing-work prerequisites into main `d2bbd30a`, whose tree exactly matches
qualified head `a553a7d3`. All five
[CI439 jobs](https://github.com/rgoza1996/Kinaiya/actions/runs/41448966365)
passed; Python 3.11 and 3.12 each passed 10,951 tests with six skips and two
deselections. All five
[Linux lifecycle jobs](https://github.com/rgoza1996/Kinaiya/actions/runs/41448966375)
also passed their 16 ordered checks. Earlier red runs remain evidence; these
passes do not reconstruct or establish a causal fix for their timing failures.
The older dated entries below retain their original source cutoffs.

The subsequent [current-process Agent claim owner](adr/0109-agent-claim-retirement.md)
retains preflight, original worker/model/control/HTTP cleanup and a separate
automatic Resources finalizer. A permanent fence prevents new effects, late
replies cannot reopen launch, and captured original clients survive replacement
and bounded shutdown. Standing claims no longer use the early per-worker legacy
restoration callback; ordinary behavior remains. The
[qualification record](../evaluation/evidence/agent-claim-retirement-2026-11-02.json)
records 30 new controlled checks and 414 existing regressions, separately
attributed source cuts, preserved failures, fixture calibration and independent
review. Applicable exact-head CI remains required for this new increment.

[CI441](https://github.com/rgoza1996/Kinaiya/actions/runs/41464568709) subsequently
passed Flutter/web, Android, iOS and Python 3.11, but Python 3.12 failed two
unchanged eight-second physical-finalization cases. PR315 remains draft and
unmerged. The follow-up source `15fbc836` removes two redundant same-call native
validation passes while retaining fresh pre-commit observation, complete graph
validation and the original transaction guards. Its
[qualification record](../evaluation/evidence/native-report-validation-2026-11-02.json)
records 188 passing affected local regressions and independent source review.
The baseline also passed a local one-shot of the two failed cases: neither local
result establishes the CI timeout cause or a causal timing fix. No deadline or
assertion was relaxed; changed-head CI is still required before merge.

These tests establish architectural behavior with controlled inference outputs.
They do not qualify model accuracy, a live stack or a demonstration. Native Task
settlement, claim/reservation and active-slot release, recurrence, inbox and
editor remain unfinished under #228 / #239. Historical records cannot reconstruct
lost original work ownership after restart. The full roadmap remains open.

## October 31 Options increment

[ADR0092](adr/0092-approval-expiry-renewal.md) adds visible paused approval
expiry, exact owner renewal into a separately reviewed permit and bounded
broker history. It preserves final one-use enforcement and unknown-receipt
handling. Static checks and PR-specific CI remain distinct; broader scoped
read/per-tool permission rules are still unfinished.

The owner-confirmed [full Options goal](options-delivery-plan.md) is tracked by
[#208](https://github.com/rgoza1996/Kinaiya/issues/208), alongside ongoing #196
and multimodal #204. [ADR0084](adr/0084-owner-execution-settings.md) adds native
service-level file-write/command Ask/Allow/Deny, tool network/YOLO inspection,
persisted step/command bounds and relative shell directory, plus embedded
Permissions, Workspace and Execution pages. Deny precedes approvals/YOLO and
mounts the native command workspace read-only. Saved receipts and actual active
state remain separate. See its PR for checks actually run; this addendum does
not change the historical source cutoff or claim completion of the twelve
Options groups, broader per-tool/scoped grants, root relocation, whole-task
deadlines/concurrency, provider editing or multimodal acceptance gates.

The following in-progress increment adds [owner note creation/revision/forget
and exact historical receipt recovery](adr/0085-converse-note-editor.md), plus a
[protected provider and credential catalog](adr/0086-owner-provider-catalog.md).
The catalog explicitly does not apply a provider to a role or establish
readiness. Native LM Studio now has a measured Agent/auxiliary complete-request
interface; no fresh model qualification follows. Current evidence is static
analysis/review; consult the associated PR for later exact-head CI/browser
evidence. Automatic memory extraction/retention, catalog role application,
ordered fallback, direct multimodal/camera and the remaining full Options groups
stay open. This addendum does not change the historical source cutoff.

[ADR0089](adr/0089-agent-catalog-models.md) subsequently adds explicit Agent
catalog selection for defaults, exact harnesses and five auxiliary text purposes,
fresh bounded task-owned adapters, exact version pins, retired-generation refusal
and retained cleanup ownership. This supersedes the catalog-application gap for
Agent only. Catalog role application for Converse/Decisions/STT/TTS, ordered
fallback and broader model qualification remain unfinished. Static review and
analysis do not establish fresh inference quality or full settings coverage.

[ADR0091](adr/0091-converse-text-model-settings.md) adds Converse text selection
through its own protected store and native operation leases, with a separate
embedded editor and exact unknown-save recovery. This supersedes the application
gap for that text role only. It is under source/static review; later PR-specific
CI and runtime evidence remain separate. Decisions/STT/TTS editing, fallback,
direct multimodal capture and the other full Options acceptance groups stay open.

## November 1 handoff and standing-work prerequisites

The owner handed the remaining Options and design work back from **Set up local
Penpot for Kinaiya** through [#208](https://github.com/rgoza1996/Kinaiya/issues/208)
and its linked issues. The handoff ended that chat's goal; the full product
requirements remain active here. The timing-sensitive Converse recovery fixture
in [#247](https://github.com/rgoza1996/Kinaiya/issues/247) was subsequently fixed
and merged through [PR248](https://github.com/rgoza1996/Kinaiya/pull/248), with all
five required CI jobs passing. This does not close the remaining Options groups.

[#228](https://github.com/rgoza1996/Kinaiya/issues/228) now has independently
qualified protected authorization, dispatch/producer metadata, retained execution
claims, native initial-task acceptance and bounded client transports on the
integration branch `codex/228-standing-work`. The latest prerequisite binds
standing inference disclosure to the full accepted proof, exact model and
captured scope; ordinary export cannot downgrade this task family. Its
[evidence](../evaluation/evidence/standing-export-admission-2026-11-01.json)
records the preserved failures, source corrections, 406 combined checks and
135 affected checks after the final SQL-bound correction. These are distinct
runs, not a count of unique tests. The [native API documentation](standing-work-api.md)
describes the actual contracts and limits.

The subsequent [internal worker adapter](standing-work-api.md#internal-agent-worker-launch)
now runs the actual Agent file-tool loop from a timely native standing admission,
with fresh primary ownership, a restricted native tool set and full standing
disclosure proofs. [Worker evidence](../evaluation/evidence/standing-agent-worker-2026-11-01.json)
records 76 worker/ownership checks, 370 typed-provider checks and 729 earlier
affected regressions; these runs overlap. Independent reviews exposed and closed
final-validation deadline and typed-v2 subset gaps. Inference is synthetic and
provider-wire transport is offline; neither establishes live model readiness.

The subsequent [permanent admission closure](standing-work-api.md#permanent-admission-closure)
orders recovery against first task acceptance in the same native transaction.
Close-first prevents later admission; admit-first preserves the exact accepted
proof. Historical lookup and a lost acknowledgement preserve that fence without
claim release. [Closure evidence](../evaluation/evidence/standing-admission-closure-2026-11-01.json)
records independent native/API/client checks, preserved missing-capability and
first-run failures, and the separately diagnosed old-control error-family
fixture correction. All prior packet schemas remain unchanged.

This remains reviewable branch work, not a merged or running timed responsibility.
Recurrence, standing controls/recovery, positive worker/effect/resource settlement,
slot release, the durable inbox and embedded owner editor remain required before
#228 acceptance or a feature PR.
The historical source cutoff above and frozen 8808 settings preview are unchanged;
this addendum establishes no live model/device or full-roadmap qualification.

## November 2 Resources finalization transport increment

[ADR0107](adr/0107-standing-physical-finalization.md) records the separately
qualified in-process physical producer. The subsequent
[ADR0108 transport](adr/0108-standing-finalization-transport.md) exposes its two
Agent-role finalization/lookup routes through the original shared operation and
HTTP cleanup owners. Complete packets, current identity, strict limits and
same-key native reconciliation remain required.

At `fab6e613`, all 46 new transport/deadline checks and 254 affected older
client/barrier/API checks passed. The
[record](../evaluation/evidence/standing-finalization-transport-2026-11-02.json)
retains the original capability-absence result, six reproduced deadline failures
and independent/source-aware distinction. These are offline architectural
checks; applicable exact-head CI and parent integration remain separate gates.
Agent claim-wide retirement and its automatic finalization caller are still
missing, followed by native settlement/release, recurrence, inbox and editor.
No model accuracy, inference, live-device or demonstration qualification follows.

## November 1 native d1 text Decisions increment

[ADR0106](adr/0106-native-d1-decisions.md) adds an explicit local native d1
provider, exact catalog/host selection, native request captures and model pins,
and embedded provider/Decisions editors. Its owner-entered confidence cutoff is
a refusal policy. Saving does not load a model or establish readiness. Native
send/read/sole-close ownership survives cancellation; a cancelled or expired
exchange cannot become a routing result after cleanup.

[Offline evidence](../evaluation/evidence/native-d1-text-integration-2026-11-01.json)
records 160 native checks, 497 legacy/authority checks and 193 post-main-merge
checks (including those 160), with original failures and justified new-fixture
corrections retained. Flutter analysis, format and a local release web build
passed. The first main-based full Flutter run had 1,016 passes and one existing
random bubble-drag failure; unchanged exact-case/module reruns passed without
erasing that result. Exact published-head CI remains a separate merge gate.
After the independently reviewed bubble and cancellation fixtures merged in
main `30fc0bf`, the complete native app passed all 1,018 Flutter tests and the
160 native checks at `bc724bb`. All 1,281 tracked pins stayed unchanged during
qualification. Production app inputs remain byte identical to the earlier
analysis/format/release-build source. The same evidence retains the original
failures and distinguishes this later pass; new exact-head CI is still required.
These controlled-response tests qualify harness behavior, independently of model
accuracy and model-dependent latency measurements.
Direct multimodal Decisions, native Omni speech, model quality/latency/VRAM and
the complete local demonstration remain unqualified under [#204](https://github.com/rgoza1996/Kinaiya/issues/204).
This increment does not change the historical cutoff or close the full roadmap.

## Milestone status

The [native operating-mode prerequisite](adr/0105-agent-operating-modes.md) for
[#217](https://github.com/rgoza1996/Kinaiya/issues/217) adds protected Off/on-demand,
native initial-task and steering acceptance ordering, full-request historical
proof and a compact Agent Chat owner control. Off refuses new admissions while
the explicit finish-already-accepted policy preserves authorized active work;
Stop, approvals and inspection remain independent of Converse. The combined
source passed 52 independent/combined native checks, additional corruption and
restart probes, 958 Flutter tests and actual Dart/HTTP/SQLite file-work and
restart/replacement checks. [Evidence](../evaluation/evidence/agent-operating-modes-2026-10-31.json)
retains failed baselines and verification limits.
[PR227](https://github.com/rgoza1996/Kinaiya/pull/227) merged after exact-head
[CI350](https://github.com/rgoza1996/Kinaiya/actions/runs/41283718366) passed all
five jobs: 7,982 Python tests on each version, 958 Flutter tests, 38 bridge tests,
and owner/companion web, Android and unsigned iOS simulator builds. Six optional
Python skips, two live exclusions and one existing warning per version remain
explicit. Independent Codex review and actual merge parents/tree were verified.
Autonomous remains unavailable. The next bounded increment is owner-authorized
timed work and a durable in-app inbox in
[#228](https://github.com/rgoza1996/Kinaiya/issues/228). Standing responsibilities,
scheduling, inbox/notifications and the broader M7 and full Options acceptance
groups remain incomplete.

The strict integration retry also exposed an existing plugin subprocess cleanup
defect, tracked by [#226](https://github.com/rgoza1996/Kinaiya/issues/226).
Its narrow repair closes actual output pipes after reaping and covers early
cancellation/setup failures. Nine new actual-process cases failed before the
repair and pass afterward; 44 existing plugin cases and all 36 affected
intelligent-UI cases pass with ownership warnings treated as errors. Independent
probes and the original failed broad run are retained in the same evidence.

Initial CI342 passed all five jobs before main advanced through the independent
STT settings increment. The clean combined merge retains both native authorities
and client cleanup paths; unchanged 52-case native and 78-case focused client
checks passed again. Updated exact-head review and CI remain separate merge
gates; the initial green run does not qualify a newer combined tree.

The subsequent [bound model-save repair](adr/0088-bound-model-settings-writes.md)
addresses [#191](https://github.com/rgoza1996/Kinaiya/issues/191): stable native
backend identity, fenced writer generations, exact historical receipt recovery
and privately scoped Flutter pending writes with bounded actual transport
ownership. Local evidence includes all 909 Flutter tests, native/command fault
and race regressions, and real Dart-to-native HTTP checks across process restart
and replacement at the same URL. [PR #214](https://github.com/rgoza1996/Kinaiya/pull/214)
merged after [all five CI jobs](https://github.com/rgoza1996/Kinaiya/actions/runs/41266352885)
passed: 7,628 Python tests on each version, 909 Flutter tests, 38 bridge tests,
and owner/companion web, Android and iOS simulator builds. Actual merge
`62b613f837937d865ca3c94261b2bb27a2ff7858` has the tested tree. This does not close
full Options #208; execution recovery is tracked separately by
[#213](https://github.com/rgoza1996/Kinaiya/issues/213).
The historical source cutoff and original roadmap acceptance gates are unchanged.

The [execution-save repair](adr/0090-bound-execution-settings-writes.md) adds its
own protected database identity and writer generation, preserves legacy runtime
1.0 first writes/replay, and scopes pending Flutter operations, drafts and notices
to their private owner/backend. Model/runtime requests share a bounded pool of
32 actual transport owners. Verification includes 153 native author checks,
41 unchanged independent native regressions, 929 full Flutter tests and 42
independent focused client cases. These checks and the three-phase HTTP check
passed again after integrating catalog-model main `4ecb6d4`; all 309 existing
main test/support paths remained byte-exact. Three additional catalog-cleanup
integration cases and 98 relevant regressions passed. Real Dart/native HTTP checks cover restart,
historical YOLO, and replacement database conflicts without inference; all owned
fixtures exited cleanly. Independent source review found no actionable finding
within this scope. [Evidence](../evaluation/evidence/execution-settings-authority-2026-10-31.json)
distinguishes retained failures, source boundaries and checks. [PR #216](https://github.com/rgoza1996/Kinaiya/pull/216)
merged after all five [CI313 jobs](https://github.com/rgoza1996/Kinaiya/actions/runs/41271962754)
passed: 7,754 Python tests on each version, 929 Flutter tests, 38 bridge tests and
owner/companion web, Android and iOS simulator builds. Actual merge
`59a3f6b65df3c35cd4ee0adbe9b5d029c6bdb572` has the tested tree. Issues #213
and #218 are closed; full Options and the original milestone gates remain open.

The first final-head run, [CI308](https://github.com/rgoza1996/Kinaiya/actions/runs/41270490307),
passed four jobs but exposed a pre-existing voice sender/disconnect completion
race on Python 3.11. [#218](https://github.com/rgoza1996/Kinaiya/issues/218) adds
a narrow exception-identity repair with the cleanup block unchanged. Two new
ASGI/native reproduction cases failed before the fix; the focused 189-case suite
then passed. An unchanged independent response probe went from eight passes and
one failure to nine passes; independent execution of the ten new cases plus the
original failing case also passed. [Evidence](../evaluation/evidence/voice-disconnect-completion-2026-10-31.json)
retains the failed run and qualification boundaries. Updated exact-head CI313
and independent review passed before PR #216 merged. Synthetic audio does not
qualify human voice or hardware.

The original [milestone exit gates](../Roadmap.md#24-milestone-roadmap) and AT01–AT48 remain unchanged. Additional owner-refinement scenarios AT49–AT61 supplement them; AT62–AT63 record the October 31 distinction between model choice, profile recommendations and architectural comparisons. These additions claim no new runtime behavior or passed acceptance. Links to tests describe existing coverage, not a new execution of those tests during documentation editing.

The November 1 Omni clarification adds [§7.2.2](../Roadmap.md#722-optional-omni-input-and-native-speech-output), [clarification §18](../clarification.md#18-optional-omni-converse-and-direct-multimodal-decisions) and AT64–AT66: optional native speech output, duplex/non-duplex timing, transcript side channels and direct multimodal Decisions input without an ASR barrier. These production paths remain unimplemented/unqualified. The October 31 CPU/synthetic media probes do not establish streaming speech output, duplex operation, GPU fit or a replacement for the modular stack.

| Milestone / tracking | Current evidence-backed scope | Remaining acceptance and limits |
|---|---|---|
| **M0 — foundation** [#1](https://github.com/rgoza1996/Kinaiya/issues/1) | Implemented reference-Linux research foundation: contracts, authenticated journal, ordered/cursor recovery, independent services, CI and threat model. [ADR0001](adr/0001-integration-contracts.md), [Session integration](../tests/integration/test_session.py), [CI](../.github/workflows/ci.yml), [threat model](security/threat-model.md). | This foundation does not establish production, clean-machine distribution or equivalent sandbox/hardware support on every platform. |
| **M1 — standalone Agent** [#2](https://github.com/rgoza1996/Kinaiya/issues/2) | Verified experimental baseline: seed tools, approvals/YOLO, revisions, cancellation and outcomes, with prior [CLI/steering/failure evidence](adr/0002-verified-integration-slice.md), [Stage B evidence](../evaluation/evidence/stage-b-2026-10-26.json) and [Agent Chat with Converse absent](../evaluation/evidence/browser-2026-10-27.json). The fresh [Mica workflow](agent-history-trial.md) adds actual complete inspect/modify/test work and independent result verification. [PR159](https://github.com/rgoza1996/Kinaiya/pull/159) supplies harness/session workspace. | These combined records support the stated baseline exit gate, not general task reliability or production readiness. Mica constructed no Converse runtime; physical process-off evidence comes from the earlier CLI/browser work. Glimmer/local-provider qualification remains open in [#186](https://github.com/rgoza1996/Kinaiya/issues/186). |
| **M1A — skills/MCP/commands** [#3](https://github.com/rgoza1996/Kinaiya/issues/3) | Partial: pinned local skills, progressive loading, invocation, native commands, local/loopback HTTP MCP and owner management. [ADR0010](adr/0010-agent-skills.md), [ADR0017](adr/0017-mcp-management.md), [MCP evidence](../evaluation/evidence/mcp-2026-10-27.json). | Genuine upstream OpenClaw/Hermes conformance, full ClawHub/GitHub/private-source acquisition, broader remote/OAuth/resources/prompts/list-change support and lifecycle matrix remain. Local synthetic fixtures do not establish every foreign skill/plugin works unchanged. |
| **M2 — Converse/voice** [#4](https://github.com/rgoza1996/Kinaiya/issues/4) | Substantial experimental implementation: independent typed/live-window conversation, playback generations, local speech/text profiles, explicit cloud adapters and context-capacity budgeting. [ADR0019](adr/0019-streaming-window-control.md), [ADR0056](adr/0056-explicit-gpu-converse.md), [ADR0057](adr/0057-converse-context-window-budget.md), [ADR0061](adr/0061-explicit-meta-converse.md), [ADR0062](adr/0062-explicit-openrouter-tts.md). | Ming 3 Tiny [#72](https://github.com/rgoza1996/Kinaiya/issues/72), the full retained-provider comparison, local dialogue quality [#97](https://github.com/rgoza1996/Kinaiya/issues/97), physical microphone/speaker/echo, natural sustained conversation, audible latency distributions, concurrent load and aggregate 8 GB GPU qualification remain open. |
| **M3 — routing/coordination** [#5](https://github.com/rgoza1996/Kinaiya/issues/5) | Substantial experimental implementation: persistent routing, separate live timing/Agent outputs, source/revision/epoch checks, durable backlog and native handoff receipts. [ADRs0019](adr/0019-streaming-window-control.md)–[0021](adr/0021-laya-decisions.md), [streaming evidence](../evaluation/evidence/streaming-windows-2026-10-27.json), [handoff receipts](agent-handoff-receipts.md). Exact inspection added by [PR160](https://github.com/rgoza1996/Kinaiya/pull/160). | Long natural voice/task conversations, fresh independent route/target accuracy and efficiency, broader/default Laya qualification and complete repeated failure/interruption gates remain. A published synthetic Laya split missed steering and is consumed evidence, not a reusable unseen holdout. [#49](https://github.com/rgoza1996/Kinaiya/issues/49), [#53](https://github.com/rgoza1996/Kinaiya/issues/53) stay broader than individual merged repairs. |
| **M4 — executable harness research** [#6](https://github.com/rgoza1996/Kinaiya/issues/6) | Protected isolated selector SDK/execution, immutable registry, independent evaluation, owner-reviewed activation and rollback are implemented experimentally. A real generated selector was evaluated and rejected. [ADR0004](adr/0004-executable-harness.md), [retained report](../evaluation/evidence/harness-2026-10-26/report.json), [provenance](../evaluation/evidence/harness-2026-10-26/provenance.json). | The 12-case screening result had baseline/candidate recall 0.167 and failed its gate; no improvement or promoted winner. `model_profile` is null and exact per-candidate API dollar cost is unavailable. Model/task-paired Agent benchmarks and complete cost reporting remain. An honest negative result is allowed by the original gate; do not retroactively require positive improvement or claim this narrow study proves general self-building. |
| **M4A — plugins/composition** [#7](https://github.com/rgoza1996/Kinaiya/issues/7) | Narrow implemented capability-acquisition experiment: Agent authored executable CSV code, isolated execution passed four frozen owner cases, later Agent work used the approved capability, and rejected update/rollback were recorded. [ADR0016](adr/0016-compute-plugins.md), [evidence](../evaluation/evidence/compute-plugins-2026-10-27.json). | General hooks, plugin commands/aliases, dependency installation/locks, foreign adapters, comprehensive update/recovery and equal-tool harness-composition experiments remain. One acquired program is not general autonomous software acquisition. |
| **M5 — Flutter/character** [#8](https://github.com/rgoza1996/Kinaiya/issues/8) | Extensive experimental UI: validated pack import/export/palettes/variants, retained panes/drafts, Home/optional Converse, Options, motion preferences, eight interactive setup bubbles, playback mouth and two Agent sidebars plus Decisions inspection. [Pack behavior](character-packs.md), [ADR0059](adr/0059-home-and-optional-converse.md), [ADR0063](adr/0063-floating-setup-bubbles.md), [ADR0064](adr/0064-speech-mouth-playback.md), [ADR0065](adr/0065-agent-sidebars.md), [ADR0066](adr/0066-decisions-owner-window.md). | Full provider/setup editors, direct multimodal input, specialized expression/work artwork, newer identity-reference integration, broader device/voice/accessibility acceptance and a product Meta asset-generation workflow remain. Existing pack/native presentation persistence is real; older ADR limitations are superseded where later work explicitly implements it. |
| **M6 — resources/reliability** [#9](https://github.com/rgoza1996/Kinaiya/issues/9) | Experimental owned-worker handoff, verified release/restoration, source-bound stop, admission and durable owner-off intent. Actual CPU voice and managed GPU Laya observations exist. [ADR0013](adr/0013-resource-handoff.md), [ADR0022](adr/0022-managed-laya-resources.md), [owner-intent evidence](../evaluation/evidence/converse-owner-intent-2026-10-27.json). | General GPU/Agent scheduling, allocator enforcement, constrained 8 GB/concurrent load, unmanaged model handoff, device loss and broader crash/uncertain-effect recovery remain. Larger development-GPU observations do not qualify the target; preserve unexplained ownership/readiness failures instead of weakening guards. |
| **M7 — proactive work/notifications** [#10](https://github.com/rgoza1996/Kinaiya/issues/10) | The [native operating-mode prerequisite](adr/0105-agent-operating-modes.md) implements Off/on-demand admission and owner controls; [PR227](https://github.com/rgoza1996/Kinaiya/pull/227) passed independent review, all five CI350 jobs and actual merge-tree verification. Task outcome notices and polling remain narrower mechanisms. [Options boundaries](options.md). | [#228](https://github.com/rgoza1996/Kinaiya/issues/228) is implementing timed responsibilities and an in-app inbox. Source/event adapters, attention policy, deduplication, quiet hours, missed-run handling and permitted notification/call escalation still need working integration and verification. Autonomous remains unavailable until a real authorized standing-work producer exists. |
| **M8 — mobile calls** [#11](https://github.com/rgoza1996/Kinaiya/issues/11) | Experimental foundations: scoped pairing/revocation, foreground invitations/literal notes, companion client, Android/iOS build targets and private presentation storage. [ADR0045](adr/0045-scoped-companion-control.md), [ADR0046](adr/0046-foreground-companion-client.md), [ADR0048](adr/0048-native-app-foundation.md), [ADR0049](adr/0049-native-presentation-storage.md). | Owner controls [#125](https://github.com/rgoza1996/Kinaiya/issues/125), real duplex media, Telecom/CallKit/push, background/locked-screen delivery, device reconnect/audio routing and in-call interactive artifacts remain. `accepted_waiting_media` explicitly is not connected audio. Compiling Android/iOS does not pass a real-device call gate. |
| **M9 — intelligent UI/external Agent** [#12](https://github.com/rgoza1996/Kinaiya/issues/12) | Bounded experimental native artifacts: Agent publishes nine declarative component types, authenticated persistent patches/actions and publication-only evidence; Converse displays the main-stage result with corner portrait/transcript, pin/close/reopen, optional fallback and unchanged audio ownership. [#165](https://github.com/rgoza1996/Kinaiya/issues/165), [ADR0068](adr/0068-intelligent-converse-artifacts.md), [contract](intelligent-ui-contract.md). | General live bindings, image/document/code viewers, automatic semantic relevance, real call/mobile media and a genuine external-Agent adapter remain. Ordinary controls and simulated design examples do not establish those capabilities. No OpenUI or LiveKit dependency is selected. |
| **M10 — distribution/hardening** [#13](https://github.com/rgoza1996/Kinaiya/issues/13) | Selected hardening is implemented: authentication/disclosure, isolation and ownership fences, bounded transports/storage, native builds and extensive deterministic CI. [Threat model](security/threat-model.md), [CI](../.github/workflows/ci.yml). | Clean-machine installation/model setup, supported hardware/provider/platform matrix, production secret/update/recovery/migration/retention flows, licensing inventory and complete accessibility/security/performance release evidence remain. The application is experimental. |

## Voice and provider profiles

Local-first remains the product preference. The concrete smallest profile is **8 GB total GPU VRAM for STT + dialogue LLM + TTS**, accounting for concurrent Decisions, caches, buffers, renderer and headroom. CPU orchestration/tokenization does not violate this requirement; CPU model inference does not qualify this GPU profile. Older CPU backends remain explicit research/alternative profiles. [GPU policy](adr/0056-explicit-gpu-converse.md) and [options](options.md) retain the separation.

Whistle, Qwen3 0.6B, Qwen3.5 2B, Kokoro and Laya are local candidates or implemented adapter choices, not a qualified winning full stack. Model identity, quantization, actual residency, context settings and complete-stack measurements are required before comparing 0.6B versus 2B memory. Suggested Liquid/LFM decision/omni and quantized Glimmer profiles remain unqualified research leads. No new model acquisition or recommendation is made by this ledger.

The owner explicitly selected cloud Converse testing: Muse Spark 1.3 **Contributor** at catalog-verified `minimal` reasoning, separate Muse Voice Transcribe STT and OpenRouter `hexgrad/kokoro-82m` TTS. [PR145](https://github.com/rgoza1996/Kinaiya/pull/145), [PR147](https://github.com/rgoza1996/Kinaiya/pull/147) and ADR0061–0062 establish opt-in adapters and bounded transport/accounting contracts. Buffered transcription/synthesis must not be called native bidirectional realtime streaming. These choices do not set Agent's model, change the local default, guarantee provider availability/price or authorize private Contributor input.

Converse's prompt uses actual measured model capacity rather than the last eight replies. [ADR0057](adr/0057-converse-context-window-budget.md), [ADR0058](adr/0058-native-leading-system-sections.md) and [context evidence](../evaluation/evidence/converse-context-window-2026-10-30.json) record prompt/system/history fixes and limits. Whole-entry history selection, output reserve, exact provider identity and optional recall have their own guards. A provider error or unknown capacity must stay visible rather than being hidden by a shorter arbitrary prompt.

Task backchannels and provider-independent TTS cleanup are implemented in [handoff/motion behavior](adr/0060-converse-handoffs-and-motion.md), [TTS normalization](../services/converse/tts_text.py) and [integration regressions](../tests/integration/test_converse_tts_text.py). The tiny local model's earlier task denials remain [negative dialogue-quality evidence](adr/0038-local-converse-vertical.md); a separate [role-context experiment](adr/0041-converse-role-context.md) also failed model qualification and was not merged. Working routing and a later cloud reply do not retroactively fix those evaluations. Literal dialogue remains in the transcript while only synthesis strips decorative emoji/smileys.

Retained provider evidence includes [Supertonic](../evaluation/evidence/supertonic3-cpu-2026-10-27.json) and [VibeVoice](../evaluation/evidence/vibevoice-transformers5-port-2026-10-28.json) CPU screens, with limited samples and disclosed misses. Decoded or first non-silent PCM, physical audible onset and subjective quality are different boundaries. No stable p95, human “feel,” universal GPU placement or all-retained-provider qualification follows from these screens. The owner deferred human testing while other independent product work proceeded.

## Decisions inspection

[PR160](https://github.com/rgoza1996/Kinaiya/pull/160) merged the private native capture/retrieval API and actual Flutter owner window. It preserves exact provider-bound request bodies, raw responses and validated output separately; historical source/session/epoch/revision and available provider/model/artifact identity; ignored, refused, reused, native override and no-inference dispositions; explicit missing/expired capture; literal text and timezone-aware bounded filters/pagination. Reuse resolves the original call. Direct Agent observations do not cause new Decisions inference.

[Capture requirements](decisions-traceability.md), [API contract](decisions-trace-api.md), [ADR0066](adr/0066-decisions-owner-window.md), [native tests](../tests/integration/test_decisions_inspection.py) and [Flutter tests](../apps/kinaiya_flutter/test/decisions_inspection_test.dart) define the limits. Reads are owner-only and separate from generic transcript readers. Provider-bound capture is prospective; earlier missing scripts/identities are not reconstructed. No rationale/summary or confidence is invented for a discriminative model. This is implemented traceability, not fresh model-quality or overall M3 acceptance.

## UI and design reconciliation

The owner-supplied concepts, then the consolidated Penpot design, govern visual composition. Penpot omits some full-harness settings; [options.md](options.md) remains the capability/status inventory. Current setup displays host declarations and saves local optional-view visibility; it does not implement arbitrary model hot-swap, camera/video/direct-audio transport, a provider editor or credential provisioning.

Home is the water scene; its current action panel has Talk with Kinaiya and Setup plus separate Sleep/Wake controls. The earlier concept's Call/Tell-only voice-bar intent is not fully reflected in that Home panel; Tell lives in other conversational controls. Their placement needs reconciliation with the later Home/optional-Converse split. Optional Converse is the close-up interaction presentation sharing Home's owner. Mascot interaction opens setup, replacing the original character→Agent transition. A saved animation switch/reduced-motion controls fades and decorative motion. The interaction view's waveform-like bars currently indicate activity, not measured amplitude. Only the mouth is driven by actual playback-amplitude data.

Eight setup bubbles have randomized valid positions, slow bounded collisions, independent hover/focus holds, dragging/flinging, morphing modals and floating Setup/View/Close. Empty space exits setup after any nested panel closes; scrolling, drag and voice Stop have separate hit/gesture ownership. [PR150](https://github.com/rgoza1996/Kinaiya/pull/150), [PR153](https://github.com/rgoza1996/Kinaiya/pull/153), [PR156](https://github.com/rgoza1996/Kinaiya/pull/156), [ADR0063](adr/0063-floating-setup-bubbles.md).

Agent's two sidebars, real catalog/session pagination and native immutable session/task pins are implemented by [PR159](https://github.com/rgoza1996/Kinaiya/pull/159). Selection is not promotion. Unassociated history remains unassociated and a host with no configured selector registry exposes native Seed Agent; a configured empty or failed catalog does not invent that fallback. The current extension kind is `context_selector.v1`, not an entire self-generated Agent runtime. Project/media libraries and arbitrary generated navigation remain broader design work. [Workspace API](agent-workspace-api.md) and [ADR0065](adr/0065-agent-sidebars.md) define uncertainty and ownership.

The default idle atlas sits on water under the moon; the bundled flat backgrounds use an anchored water contact and responsive desktop/phone artwork. [ADR0055](adr/0055-seated-idle-and-live-timing.md). A confirmed owner-off or unavailable Converse shows the sleeping Home sprite, independently of Agent availability; the visual does not assert owner intent. A resource handoff alone does not imply sleep.

Playback-synchronized close-up mouth motion and restrained generated mouth poses are merged in [PR158](https://github.com/rgoza1996/Kinaiya/pull/158). Actual decoded PCM/playback timing drives amplitude states; silence, Stop, stale generations and motion preferences close the mouth. Timed viseme input is optional; current providers supply no qualified phoneme timing. The revised seated idle and Converse portraits use the updated hair highlights and chest mole; the older core and activity atlases may still use the original design.

The latest Decisions desktop mockup is complete as a design; the design chat reports condensed mobile scripts and visual-only prototype filters/copy controls. Production has its own native-backed literal inspection and responsive tests. Those are separate artifacts: neither the prototype's examples nor production code prove every Penpot frame is finished or synchronized.

## Intelligent UI

[#165](https://github.com/rgoza1996/Kinaiya/issues/165) adds the bounded native v1 slice described by [ADR0068](adr/0068-intelligent-converse-artifacts.md). Agent creates the content; **Converse displays it**. A generic component renderer is used rather than scenario-specific demo pages. Native storage pins session/thread/epoch/task/objective, content digest/revision and separately persisted view state. Publication evidence proves publication only. User interactions change presentation state or prefill an ordinary scoped message; they grant no tool permission and start no model call.

The main-stage transition keeps the same portrait, transcript, composer, drafts and keyboard focus; a collapsible transcript appears above the corner portrait, Call/Tell/Stop remain reachable, and narrow/reduced-motion layouts are tested. Pin, close, chooser reopen, active editing, late older-task ordering and connection/session/epoch changes have explicit ownership. Rich rendering has a saved optional fallback. This is a text-capable runtime slice; mobile calls, streaming subscriptions and automatic topic-based relevance are not implemented by it. AT61 and the parent M9 gate stay open.

Verification and synthetic live results are recorded in the [retained evidence](../evaluation/evidence/intelligent-ui-2026-10-30.json) and associated PR. The live text test keeps Converse and its explicitly selected Decisions provider at Muse Spark 1.3 Contributor `minimal`, and Agent independently at `xhigh`, through the unchanged development budget guard. The sales task completed with native publication evidence; a later database task published usable native views but failed on its provider response budget. Long publication history corruption exposed by that run is repaired with bounded native receipts. Laya's new-task routing misses remain open in [#168](https://github.com/rgoza1996/Kinaiya/issues/168). Browser checks cover persisted selectors, schema details, close/reopen, Ask drafts, readable fallback and narrow layout. Only fresh fictional public-synthetic inputs are used. Model quality and voice latency require separate human/media tests.

The post-repair database test still repeated publication and failed on invalid
model arguments; [#169](https://github.com/rgoza1996/Kinaiya/issues/169) retains
that qualification gap. Native publication/display works independently of the
truthfully failed task. General Agent completion reliability is not established
by this slice.

The bounded [decoding diagnostic repair](ui-decode-diagnostics.md) distinguishes
constant JSON/wrapper rejection reasons in authenticated failed outcomes while
preserving error text, parser guards, terminal failure and prior usable
artifacts. It retains no raw model/parser content and performs no retry or
automatic finish. Synthetic adapter/SQLite checks verify that distinction;
the historical invalid value and repeated creation behavior remain unqualified
under #169. See [ADR0071](adr/0071-constant-ui-decode-diagnostics.md).

## Typed Meta action experiment

An experimental explicit `typed-v2` Meta Agent profile is available for #169. It
projects all native operations and the nine existing UI data shapes into closed
per-action branches, preserving native permissions and completion authority.
The compatibility default and running previews remain unchanged. See the
[wire contract](meta-typed-actions.md) and [ADR0072](adr/0072-typed-meta-action-wire.md).
At source `87f5307`, 524 targeted checks passed. Meta admitted the full protocol
schema; the same six public tasks then produced five native successes and one
output-budget failure. Independent artifact grading found three passes, two
partial normalization examples with unexplained added data, and one failure
without a deliverable. No repeated successful creates occurred in that run.
The [retained evidence](../evaluation/evidence/meta-typed-actions-2026-10-31.json)
records all 27 task calls, the separate admission, costs, failures and limits.
These consumed development examples do not establish broad improvement or
completion reliability; #169 stays open. Exact-head CI is tracked in the PR.

## Native tool advertisement

The bounded [#171](https://github.com/rgoza1996/Kinaiya/issues/171) advertisement
repair shares one immutable per-inference tool snapshot across the seed prompt,
Meta wire schema, native membership checks and capability inspection. Actual
task harness pins qualify selector availability; existing action approvals,
disclosure and selected-target brokers remain authoritative. The
[contract](native-tool-advertisement.md) and [ADR0070](adr/0070-task-qualified-tool-advertisement.md)
describe the bounded native identity projection, concurrent request scope and
negative native refusal receipts. MockTransport/native integration checks are
in [the advertising suite](../tests/integration/test_agent_tool_advertising.py).
That identity repair left #171's selected schema/permission facts and bounded
cross-catalog discovery open. The subsequent [PR178](https://github.com/rgoza1996/Kinaiya/pull/178)
implements that remainder: one read-only `tool_catalog` and authenticated API
share native logical schemas, disclosure-filtered skills, passive MCP metadata
and approved plugin metadata. Source/version and actual task-pin facts remain
distinct. Inspection neither invokes nor installs a capability, and its receipts
cannot ground task completion. Retained native guards stop dependent work when
disclosure is withdrawn, including after prompt-history eviction.

[ADR0074](adr/0074-progressive-tool-discovery.md), the
[catalog contract](progressive-tool-catalog.md) and the
[retained evidence](../evaluation/evidence/progressive-tool-catalog-2026-10-31.json)
record 1,036 focused checks on the corrected functional source and two bounded
real Contributor xhigh cases, one per wire format, that inspect a native schema,
read a public synthetic file and finish with actual read evidence. Both earlier
failed cases remain recorded; this is not general model-reliability or live
foreign-target qualification. Exact final-head CI is recorded on the PR.
Clarification §§14–15's optional Tool Library, installation lifecycle and formal
verification remain design work. Gateway configuration is not proof that a
foreign target is authorized, installed or working.

## Complete Agent context

[#179](https://github.com/rgoza1996/Kinaiya/issues/179) repairs two observed
Agent context losses: clipping complete file results to 2,000 characters and
retaining only eight history messages. Successful native reads now return a
whole stable bounded UTF-8 file or explicitly refuse it. Exact complete-request
counts select chronological whole action/result exchanges while protecting
instructions, the current objective/revision and the newest exchange. Native
evidence, approvals, source/catalog disclosure floors and completion checks
remain independent of the selected model history.

[ADR0075](adr/0075-complete-agent-context.md) records the contract and native
source admission before each count/generation. The immutable failed M1
repository case remains a failure: 18 successful provider responses produced no
edit or command; its [audit](../evaluation/evidence/agent-history-baseline-2026-10-31.json)
is retained unchanged. Data loss is proven; its repair does not establish the sole
cause of repeated reads or qualify general repository work. Source-bound
[regressions](../tests/integration/test_agent_context_admission.py) exercise real
file/journal/provider code through synthetic HTTP. Real provider counting,
future repository cases and exact-head release checks remain separate evidence.
Previously unmeasured Agent adapters now refuse explicitly until they implement
complete-count admission; model names and approximate token estimates supply no
capacity. Converse's separate budgeting interface is unchanged.

The separately frozen [Mica workflow](agent-history-trial.md) subsequently passed
one actual inspect/modify/test attempt: three complete pre-write file observations,
a two-line source correction, the exact 14-test public command and eight separate
host-graded cases. Six count/generation pairs were byte-identical. Independent
artifact review checked 208 consistency predicates and the general candidate fix.
The trial constructed no Converse or Decisions runtime and preserved unrelated
host services. This is new bounded execution evidence; the earlier failure is
unchanged, and the different cases are not a paired causal comparison.

Final upload fences also revalidate retained skill/plugin pins and native
transcript provenance, including causal ancestors of retrieved assistant replies.
These remain disclosure dependencies after prompt eviction and grant no task
authority. Scope withdrawals in count/generation hooks and after generation are
covered by [native regressions](../tests/integration/test_agent_retained_transcript.py)
and [broker regressions](../tests/integration/test_agent_retained_disclosure.py).
Missing or over-bound provenance refuses the request rather than dropping a
dependency. This does not qualify general repository work or a new model default.

The November 1 [retrieval audit](../evaluation/evidence/agent-transcript-retrieval-gap-2026-11-01.json)
remains an unchanged failure record: a complete 3,855-character stored entry
produced a 2,000-character model-facing prefix without continuation or truncation
labels. The later [#255](https://github.com/rgoza1996/Kinaiya/issues/255)
integration adds [bounded transcript pages](agent-transcript-retrieval.md), exact
resolved/immutable continuation, native fixed-highwater discovery and explicit
legacy clipping. Decisions still selects immediate references; full transcript
persistence and Agent's authorized on-demand retrieval remain independent.

[Source-bound evidence](../evaluation/evidence/agent-transcript-paging-2026-11-01.json)
records 595 codec and tool-contract cases passing at `16ec2b4` and 182 expanded
transcript/runtime cases passing at `ff02f0c`. These groups share 92 cases and
are not additive. A separate 296-case old-regression group at `166bee3` retained
292 passes and four failures waiting two seconds for standing-client close to
start. Plain four-case follow-ups passed on both source versions, and the two
predecessor modules plus all 49 finalization-client cases passed 144/144. One
instrumented pre-feature case reproduced the timeout after 2.075 seconds before
close, including 2.068 seconds of CPU; actual cleanup then joined once. The trigger in the original
296-case process remains unresolved; these follow-ups do not establish that all
old regressions pass. Two additive scan schemas preserve all 190 earlier schemas
byte for byte.

This is integration evidence, not main or release qualification. The existing
128 retained context roots, 256 provenance nodes and actual native export
admission remain required; page checks are bounded asynchronous observations.
No paid inference, live backend operation or model configuration change was part
of this work. It does not qualify physical media, an Omni pipeline or M3.

The subsequent [finalization context-cost repair](../evaluation/evidence/standing-finalization-context-cost-2026-11-01.json)
at `15ea5117` passed the exact unchanged 296-case group, alongside separate 127
contract/client and 96 native/Resources cases. These overlapping scopes do not
establish full-project CI or reconstruct the earlier process's trigger. Complete
validation and cleanup assertions remain required; the original failures remain
preserved. That run predates the later [in-process Resources producer](adr/0107-standing-physical-finalization.md)
and [scoped finalization transport](adr/0108-standing-finalization-transport.md).
Agent claim-wide retirement and its automatic finalization caller, native Task
settlement, claim/reservation and active-slot release, recurrence, inbox and
editor remain unfinished.

The draft integration now includes the actual [Resources binding and operation
barrier](standing-work-api.md#resources-prework-binding-and-operation-barrier):
Agent obtains a genuine prepared claim and Resources binding before new model
allocation/admission, while Resources fences matching captures and retains their
original HTTP/native/process cleanup owners. Historical bindings remain readable
but cannot permit a new launch after restart or sealing. The final integrated
180-case group passed at `e70a6e6`; the
[verification record](../evaluation/evidence/standing-resource-barrier-2026-11-01.json)
preserves original failures, strict-protocol fixture changes, independent review
and overlapping qualification groups. A genuine repeated-shutdown regression is
repaired without treating closed flags as cleanup proof. Exact-head full-project
CI is still required in draft [PR #259](https://github.com/rgoza1996/Kinaiya/pull/259).
Drained native context still supplies no physical report, settlement or
claim/reservation release, and the remaining standing-work chain is unchanged.

Agent's restoration notification now runs after the original worker and actual
model cleanup end, with captured record/worker/lease/client guards. Shutdown
retains each notification and its exact client's sole close operation; replacing
the configured client cannot lose original cleanup. Pending and failed operations
remain visible to the native workspace boundary, and task work evidence is
preserved. The [post-worker completion contract](standing-work-api.md#agent-resource-completion-after-worker-retirement)
and [evidence](../evaluation/evidence/agent-post-worker-resource-completion-2026-11-01.json)
record 154 passing integrated cases at `e259c45`, including 24 independently
frozen cases. Earlier failures and overlapping groups remain recorded. This is
local runtime ordering, not full Agent retirement testimony or physical Resources
finalization. Native settlement, active-claim release, recurrence and inbox work
remain open; latest-head full-project CI is still required.

The subsequent CI failure was reproduced as obsolete Resources test fixtures:
eight router cases lacked the real coordinator composition boundary, and endpoint
doubles lacked the native stream-close registry. The fixture-only correction
preserves production code, all 102 original assertions, parameter sets and
deadline/error checks. Its [evidence](../evaluation/evidence/resources-fixture-ownership-2026-11-01.json)
retains the original 9 failures and 31 teardown errors, independent held/failed
original-close controls, and 77 passing integrated cases at `ee758e7`. A pending
close still prevents retirement and a failed close remains unavailable. This
does not establish full-project CI, model readiness or physical finalization.

The next full CI run at `9a1de6a` passed 10,140 Python3.11 cases but failed the
unchanged four-second Resources handoff case; Python3.12 was cancelled. The
original trigger remains unresolved. Read-only local phase observations and a
profiler-induced timeout are retained without treating either as a reconstruction
of that CI failure. A reviewed six-line change now reuses two compiled scalar
validators while freshly validating every actual input; no payload, proof,
authority or validation result is cached. At coherent source `15c222b`, the
[qualification record](../evaluation/evidence/standing-ci-coherent-2026-11-01.json)
records 215 passing Python cases and all 1,071 Flutter tests, plus analysis,
format and an artifact-only web build. The Python group includes the unchanged
four-second case and the reviewed Converse recovery fixture. These are harness
checks with controlled responses, not model-accuracy tests. Passing intentional
failed-cleanup cases demonstrates retained uncertainty, not positive retirement.
The separately reviewed steering-fixture replay then passed all 69 native-mode
cases at `8e345fa`; it changes no production code and is recorded separately from
the 215-case run.
Exact-head full-project CI and the physical/settlement/recurrence chain remain
required; the disconnected preview is unchanged.

## Initial Agent submission durability

The bounded [#199](https://github.com/rgoza1996/Kinaiya/issues/199) implementation
uses atomic native submission slots, strict original-request provenance and owned
client cleanup. Unconfirmed acceptance remains paused with a fixed HTTP503;
negative observations cannot release an uncertain key for another admission.
Only the original direct creation receipt can permit one local launch after fresh
authority checks. Retained and recovered receipts preserve native identity and
model pins without execution, including authentic pre-scope local-only records.
Task ID collisions refuse rather than substitute another session or overwrite a
retained task. See [ADR0087](adr/0087-agent-submit-admission.md).

The [verification record](../evaluation/evidence/agent-submit-admission-2026-10-31.json)
binds source/tests and the lead's 396 passing integrated cases, additional
overlapping review groups, initial failures and corrections. Existing assertions
remain intact while test journals explicitly implement the new native protocol.
The interrupted earlier full local run is not a pass; applicable exact-head CI is
required in the associated PR before merge. This is an M1/M6 reliability slice,
not general task reliability, a durable outbox, distributed execution lease or
exactly-once third-party effects. Upgrade requires quiescing old Agent and Session
writers; no running preview was changed during this verification.

## Agent completion durability

The bounded [#167](https://github.com/rgoza1996/Kinaiya/issues/167) repair uses
one frozen native success append and positive receipt/read-back confirmation.
Live state remains verifying until confirmed; uncertainty is paused with no
success summary, fallback terminal write or replay of work. A finalization fence
also arbitrates steering, cancellation and shutdown. See the
[contract](agent-completion-confirmation.md), [ADR0069](adr/0069-confirmed-agent-completion.md)
and deterministic [receipt](../tests/unit/test_agent_completion_confirmation.py),
[recovery](../tests/integration/test_agent_completion_recovery.py) and
[race](../tests/integration/test_agent_completion_races.py) tests.
This fixes final-outcome confirmation for legacy and UI tasks; it does not
qualify general model task reliability ([#169](https://github.com/rgoza1996/Kinaiya/issues/169)),
online owner reconciliation, arbitrary external-effect transactions or the full
M1/M6 production gates. Exact execution evidence is recorded with the PR/CI.
The [bounded verification record](../evaluation/evidence/agent-completion-2026-10-31.json)
preserves the failing prior baseline and independent checks.

## Worker ownership diagnostics

[#176](https://github.com/rgoza1996/Kinaiya/issues/176) adds constant observations
to the existing pre-grant worker verifier after CI231 refused ownership in the
memory lifecycle test. It preserves every ownership predicate, read/close order,
grant boundary and legacy outcome. No retry or timing relaxation is introduced.
The [contract](worker-bootstrap-diagnostics.md),
[ADR0073](adr/0073-worker-bootstrap-refusal-diagnostics.md) and
[bounded evidence](../evaluation/evidence/worker-bootstrap-diagnostics-2026-10-31.json)
retain the failure and verification scope. The cause was not reproduced locally;
this diagnostic slice does not fix general startup reliability or close
[#9](https://github.com/rgoza1996/Kinaiya/issues/9) or the M6 gate.

## Client reliability

The owner prioritized the intermittent bubble CI failure and trailing-slash connection failure before further features. [#163](https://github.com/rgoza1996/Kinaiya/issues/163) replaces a randomized, net-displacement test with fixed initial positions/velocities, a measured forward release gesture and frame-by-frame stationary-pointer re-entry/escape checks. Production physics and fresh random layout remain unchanged. A deliberate sticky-hover mutation fails the replacement test. The original failing CI runs and the pinned Flutter velocity diagnosis remain documented in [ADR0063](adr/0063-floating-setup-bubbles.md#deterministic-release-regression-163); the exact random layout responsible for either CI failure was not retained.

[#151](https://github.com/rgoza1996/Kinaiya/issues/151) adds one shared service-root normalizer at profile and client boundaries. Bare, trailing-slash and outer-whitespace spellings use identical Session/Agent/Converse paths; accepted reverse-proxy prefixes also survive WebSocket conversion. Invalid or ambiguous paths, URL credentials/query/fragment and port zero are rejected with bounded errors. Owner setup retains its remote-HTTPS requirement; authentication, disclosure and provider choices retain their existing contracts. [ADR0067](adr/0067-canonical-service-roots.md) maps client, setup, auxiliary APIs and real loopback WebSocket verification.

Local evidence uses pinned Flutter 3.47.8: `flutter test --no-pub` passed 771 tests after the production fixes, before the final WebSocket test was added; `flutter test --no-pub test/events_service_root_test.dart test/service_root_test.dart` then passed all nine tests at the cutoff. `flutter analyze --no-pub` and 33 `node --test web/audio_bridge.test.js` tests passed. The loopback test runs actual HTTP upgrades and first-frame auth with synthetic data, without live Kinaiya services or paid inference. Full builds and exact-head CI are recorded in the associated PR rather than inferred from local test counts. This work does not change the running preview, production provider settings or milestone acceptance gates.

Two later test-only repairs preserve production timing and actual ownership.
[#273](https://github.com/rgoza1996/Kinaiya/issues/273) scopes an injected restart
fault to the blocked append and retains the acquired response's original close;
its full 158-case recovery module passed. [#277](https://github.com/rgoza1996/Kinaiya/issues/277)
retains the genuine Session-read child inside the deliberately cancellation-resistant
steering fixture, with an explicit delayed-read gate and the original whole
50ms request bound. All 69 native-mode tests passed at `ec44121`. The
[restart evidence](../evaluation/evidence/restart-barrier-fault-2026-11-01.json)
and [steering evidence](../evaluation/evidence/steer-preflight-fixture-2026-11-01.json)
retain original CI failures, controlled diagnostics, independent review and
remaining limits. These are harness checks, not model-accuracy qualification;
applicable exact-head CI is still required before merge.

## Optional Converse memory

The Korina DAG began as a prototype specification, not an existing implementation to port. Current opt-in [memory core](adr/0047-converse-memory-core.md), [selected recall](adr/0051-converse-selected-recall.md) and [owner UI](adr/0052-converse-memory-owner-ui.md) implement scoped owner-curated source-pinned notes, immutable hard dependencies, correction/refutation reconciliation, bounded complete closure, forgetting and explicit selected use. Saved namespace access and runtime selected use are separate; runtime use starts off after restart. Another backend remains an explicit interface/compatibility responsibility, not a claim that a second backend is already delivered.

This memory is Converse-only, local-only in the current slice, optional and supplementary to the authoritative transcript. Disabled/unavailable memory leaves ordinary dialogue and Agent/Decisions responsibilities intact. No automatic transcript extraction, semantic relevance ranking, note-creation/editor UI or measured continuity improvement is established. Count the entire recall-augmented prompt and fence stale derived history before publishing or sending it.

## Research and release interpretation

- **Modular voice:** Transport, cancellation and inference observations are real but bounded. Human naturalness, physical audible/echo behavior, robust long conversations, comparable full-stack latency and the 8 GB GPU profile remain unverified release gates.
- **Fixed-capability harness optimization:** Retain the failed selector study and incomplete exact-cost/model-profile fields. A valid negative result is evidence; improved model/task performance is not demonstrated. Do not retune against consumed held-out answers or substitute stronger models/tools without reporting the changed experiment.
- **Capability acquisition:** The CSV algorithm demonstrates one real generated, isolated, registered and reused capability. It does not prove general acquisition, arbitrary dependency installation or the sign-language/reverse-engineering examples in clarification.md.
- **Mobile and intelligent UI:** Scoped foreground signaling/native builds and simulated layout examples alone do not establish generated artifacts or call media. The native artifact slice has its own bounded runtime evidence; two-way media, system/background calls and external-Agent portability remain unverified.
- **CI/release:** [PR159 CI](https://github.com/rgoza1996/Kinaiya/actions/runs/41154288948) and [PR160 CI](https://github.com/rgoza1996/Kinaiya/actions/runs/41154304593) passed Python, Flutter/web/companion, Android and iOS checks at the integrated content. Browser/native synthetic evidence is described in their PRs. This does not qualify every physical device, arbitrary provider, private data flow or complete roadmap gate. A local development preview is not production distribution.

## Remaining order and maintenance

Follow [the reconciled implementation order](../Roadmap.md#immediate-implementation-order): finish documentation reconciliation; stabilize current source/connection/provider/task truth; proceed with bounded independent UI/settings/memory/mobile foundations; qualify voice with the owner; complete fresh budgeted research; deliver proactive/media/artifact capabilities by their dependencies; then qualify distribution. Human tests remain pending until actually performed; independent work can proceed without pretending those gates passed.

Each consequential change should update its owner decision/requirement, ADR or contract, acceptance mapping and this status/evidence ledger in the same PR. Record exact source, tested environment, actual versus deterministic evidence, failures and remaining gates. Update the corresponding tracking issue when appropriate, but do not close a parent milestone merely because one slice merged. Keep original acceptance obligations unless the owner explicitly changes them; identify that decision and migration consequences. Do not copy live user evidence into public artifacts or reset development spending uncertainty to obtain a pass.

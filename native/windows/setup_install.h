#ifndef KINAIYA_SETUP_INSTALL_H_
#define KINAIYA_SETUP_INSTALL_H_

#include "setup_json.h"
#include "setup_preflight.h"
#include "setup_release.h"

#include <cstdint>
#include <functional>
#include <string>
#include <vector>

namespace kinaiya::setup {

struct StageProgressInfo {
  std::string phase;
  uint64_t done = 0;
  uint64_t total = 0;
  std::string message;
};

using StageProgressCallback = std::function<void(const StageProgressInfo&)>;

// Serializes InstallLayout to a JsonValue object {install, data, config, workspace, cache, bin}.
JsonValue LayoutToJson(const InstallLayout& layout);

// Returns current executable full path (refusing reparse points).
bool GetCurrentExePath(std::wstring& path_out);

// Resolves kinaiya-desktop.exe next to current exe or in layout.bin.
bool ResolveDesktopLauncherPath(const InstallLayout& layout,
                                const std::wstring& self_exe,
                                std::wstring& out);

// Resolves active generation python.exe and source directory from layout.install\current.json
// and receipt.json (with owner-only and non-reparse verification).
bool ResolveActiveSourceAndPython(const InstallLayout& layout,
                                  std::wstring& python_exe_out,
                                  std::wstring& source_root_out,
                                  std::string& error_out);

// Resolves python.exe + source directory for recovery (active generation, or pending generation
// source + discovered qualified Python).
bool ResolveRecoverySourceAndPython(const InstallLayout& layout,
                                    const std::wstring& explicit_python,
                                    std::wstring& python_exe_out,
                                    std::wstring& source_root_out,
                                    std::string& error_out);

// Executes Step B: <python_exe> -s -E -X utf8 -m core.platform.win32_sandbox --preflight-probe
// in `source_root` and fails closed on non-zero exit or {"ok": true} absence.
bool RunStepBSandboxProbe(const std::wstring& python_exe,
                          const std::wstring& source_root,
                          std::string& error_out);

// Invokes <python_exe> -I -X utf8 <source_root>\services\distribution\setup_bridge.py --action <action>
// passing stdin JSON over an anonymous pipe (zero secrets in argv) and parsing stdout JSON.
bool InvokeSetupBridge(const std::wstring& python_exe,
                       const std::wstring& source_root,
                       const std::string& action,
                       std::string& stdin_json_mutable,
                       JsonValue& response_out,
                       std::string& error_out,
                       uint32_t timeout_ms = 600000,
                       const std::wstring& cwd_override = L"");

// Full Stage I download/verify/bootstrap-extract/Step-B/stage_runtime/shell-integration pipeline.
bool InstallOrUpdateFromRelease(const InstallLayout& layout,
                                const PythonCandidate& python,
                                const ResolvedRelease& release,
                                const std::wstring& self_exe,
                                bool shell_integration,
                                bool desktop_shortcut,
                                const StageProgressCallback& progress_cb,
                                JsonValue& stage_response_out,
                                std::string& error_out);

// Registers/unregisters per-user Start Menu .lnk, optional Desktop .lnk, and HKCU Uninstall key,
// tracked via layout.install\shell-integration.json.
bool RegisterShellIntegration(const InstallLayout& layout,
                              const std::string& display_version,
                              bool create_desktop_shortcut,
                              std::string& error_out);
void UnregisterShellIntegration(const InstallLayout& layout);

// Temp maintenance self-reexec helpers for safe self-deleting uninstall.
bool IsExeInsideDirectory(const std::wstring& exe_path, const std::wstring& dir_path);
bool LaunchTempMaintenanceSelf(const std::wstring& self_exe,
                               const std::vector<std::wstring>& args,
                               std::string& error_out);
void ScheduleSelfDeleteOnExit(const std::wstring& target_exe_path,
                              bool remove_parent_dir = false);

// High-level bridge wrappers for wizard & maintenance actions.
bool BridgeLoadDefaults(const InstallLayout& layout,
                        JsonValue& out,
                        std::string& error_out);
bool BridgeDiscoverModels(const InstallLayout& layout,
                          JsonValue payload,
                          JsonValue& out,
                          std::string& error_out);
bool BridgeCommitSetup(const InstallLayout& layout,
                       JsonValue payload,
                       JsonValue& out,
                       std::string& error_out);
bool BridgeProbeConnection(const InstallLayout& layout,
                           JsonValue payload,
                           JsonValue& out,
                           std::string& error_out);
bool BridgeIssuePairing(const InstallLayout& layout,
                        JsonValue& out,
                        std::string& error_out);
bool BridgeDoctor(const InstallLayout& layout,
                  bool probe_services,
                  JsonValue& out,
                  std::string& error_out);
bool BridgeRecover(const InstallLayout& layout,
                   const std::wstring& explicit_python,
                   JsonValue& out,
                   std::string& error_out);
bool BridgeRollback(const InstallLayout& layout,
                    const std::wstring& explicit_python,
                    const std::string& generation_id,
                    JsonValue& out,
                    std::string& error_out);
bool BridgeUninstall(const InstallLayout& layout,
                     const std::wstring& explicit_python,
                     bool delete_data,
                     const std::string& confirmation,
                     JsonValue& out,
                     std::string& error_out);

// Launches installed desktop client (kinaiya-desktop.exe or active generation kinaiya_flutter.exe).
bool LaunchInstalledDesktop(const InstallLayout& layout,
                            bool from_setup,
                            std::string& error_out);

}  // namespace kinaiya::setup

#endif  // KINAIYA_SETUP_INSTALL_H_

#ifndef KINAIYA_SETUP_PREFLIGHT_H_
#define KINAIYA_SETUP_PREFLIGHT_H_

#include <cstdint>
#include <string>

namespace kinaiya::setup {

inline constexpr uint32_t kMinWindowsBuild = 22000u;
inline constexpr uint64_t kMinFreeDiskBytes = 1024ULL * 1024ULL * 1024ULL;  // 1 GiB

struct PythonCandidate {
  std::wstring executable;
  std::wstring base_prefix;
  std::wstring prefix;
  std::string version;
  std::string machine;
};

struct InstallLayout {
  std::wstring install;
  std::wstring data;
  std::wstring config;
  std::wstring workspace;
  std::wstring cache;
  std::wstring bin;
};

struct PreflightReport {
  bool ok = false;
  bool elevated_or_admin = false;
  uint32_t windows_build = 0;
  std::string architecture;
  uint64_t free_disk_bytes = 0;
  PythonCandidate python;
  std::string sandbox_probe = "not_run";
  std::string error;
};

// Returns true if the current process is elevated (TokenElevation) OR is an
// active member of BUILTIN\Administrators (S-1-5-32-544), OR if either check
// fails (fail-closed).
bool IsProcessElevatedOrAdmin(std::string& reason_out);

// Checks Windows 11 (Build >= 22000) and x86_64 (AMD64) architecture.
bool CheckWindows11X64(uint32_t& build_out,
                       std::string& arch_out,
                       std::string& error_out);

// Computes canonical default layout under %LOCALAPPDATA%\Kinaiya and
// %USERPROFILE%\Kinaiya Workspace.
bool DefaultLayout(InstallLayout& out, std::string& error_out);

// Validates a candidate path is a local drive absolute path without control
// characters, reparse-point ancestors, or protected OS roots/trees.
bool ValidateSafeLocalDirectoryPath(const std::wstring& path,
                                    std::wstring& normalized_out,
                                    std::string& error_out);

// Validates all 6 layout directories are safe, disjoint, non-reparse, outside
// protected OS roots, and have >= 1 GiB free disk space on install drive.
bool ValidateDisjointLayout(const InstallLayout& layout,
                            uint64_t& free_bytes_out,
                            std::string& error_out);

// Discovers and validates a qualified Python 3.11-3.14 x86_64 interpreter
// with venv + ensurepip, rejecting WindowsApps stubs and reparse points.
bool DiscoverQualifiedPython(const std::wstring& explicit_python,
                             PythonCandidate& out,
                             std::string& error_out);

// Executes Step A native Win32 AppContainer preflight probe (positive no-op,
// negative owner-only canary read, negative 127.0.0.1:80 socket connect).
bool RunStepAAppContainerProbe(const PythonCandidate& python,
                               std::string& error_out);

// Runs full preflight (elevation refusal -> Windows 11 x64 -> Python -> Layout
// + 1 GiB disk -> Step A AppContainer probe).
PreflightReport RunHostPreflight(const InstallLayout& layout,
                                 const std::wstring& explicit_python,
                                 bool run_sandbox_probe = true);

// Helper: resolves existing recorded layout from %LOCALAPPDATA%\Kinaiya\config\install-root.json
// or default install\layout.json if present. Returns false if not installed.
bool TryLoadExistingLayout(InstallLayout& out, std::string& error_out);

}  // namespace kinaiya::setup

#endif  // KINAIYA_SETUP_PREFLIGHT_H_

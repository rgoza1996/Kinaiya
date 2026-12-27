#ifndef KINAIYA_HOST_BRIDGE_H_
#define KINAIYA_HOST_BRIDGE_H_

#include <cstdint>
#include <map>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

namespace kinaiya::win {

inline constexpr wchar_t kDesktopOnboardingFileName[] = L"desktop-onboarding.json";
inline constexpr size_t kDesktopOnboardingMaxBytes = 4096;

struct HostBridgeOptions {
  // When non-empty, overrides %LOCALAPPDATA%\Kinaiya as the root containing
  // config\, install\, data\, cache\, bin\, and app\.
  std::wstring kinaiya_root_override;
  // When non-empty, overrides the app directory used for DPAPI credential
  // and desktop-onboarding.json storage (defaults to <kinaiya_root>\app).
  std::wstring app_data_override;
  uint32_t health_poll_interval_ms = 100;
  uint32_t graceful_stop_timeout_ms = 3000;
};

struct HostBridgeError {
  std::string code;
  std::string message;
};

struct SubsystemTopologyInfo {
  bool agent = true;
  bool converse = false;
  bool decisions = false;
  std::string mode = "agent";
};

struct ServicePortsInfo {
  int session = 8760;
  std::optional<int> agent;
  std::optional<int> converse;
  std::optional<int> decisions;
};

struct RedactedProviderInfo {
  std::string kind;
  std::string base_url;
  std::string model;
  bool allow_cloud = false;
  std::optional<std::string> credential_env;
};

struct InstallationInspection {
  bool ok = false;
  HostBridgeError error;
  bool installed = false;
  bool configured = false;
  std::optional<std::string> install_root;
  std::map<std::string, std::string> layout;
  std::optional<std::string> generation;
  SubsystemTopologyInfo topology;
  ServicePortsInfo ports;
  std::optional<std::string> workspace;
  std::map<std::string, RedactedProviderInfo> providers;
  bool onboarding_completed = false;
};

struct LocalHostStatus {
  bool running = false;
  bool owned_by_desktop = false;
  bool external_owner = false;
  std::map<std::string, bool> ports_ready;
  std::optional<std::string> last_error;
};

struct StartLocalHostResult {
  bool ok = false;
  HostBridgeError error;
  bool running = false;
  bool owned_by_desktop = false;
  bool external_owner = false;
  std::map<std::string, int> ports;
};

struct PairLocalDesktopResult {
  bool ok = false;
  HostBridgeError error;
  bool paired = false;
  std::string device_id;
  std::string session_url;
  std::string agent_url;
  std::string converse_url;
  std::optional<std::string> decisions_url;
};

struct IssueOwnerPairingCodeResult {
  bool ok = false;
  HostBridgeError error;
  std::string pairing_code;
  int64_t expires_at = 0;
  std::string session_url;
};

struct CompleteOnboardingResult {
  bool ok = false;
  HostBridgeError error;
  bool completed = false;
};

struct LaunchSetupWizardResult {
  bool ok = false;
  HostBridgeError error;
  bool launched = false;
};

// Validates that `url` is strictly loopback HTTP/HTTPS (`127.0.0.1`,
// `localhost`, or `[::1]`) with an explicit or valid port, no userinfo, no
// query, and no fragment.
bool IsLoopbackServiceUrl(std::string_view url,
                          std::wstring& host_out,
                          uint16_t& port_out,
                          bool& is_https_out,
                          std::string& base_path_out);

// Computes lowercase hex SHA-256 of an open file handle using Win32 BCrypt.
bool ComputeFileSha256Hex(HANDLE file_handle, std::string& sha256_hex_out);

// Stops any desktop-owned local host processes across active bridge instances.
void ShutdownOwnedLocalHosts();

class KinaiyaHostBridge {
 public:
  explicit KinaiyaHostBridge(HostBridgeOptions options = {});
  ~KinaiyaHostBridge();

  KinaiyaHostBridge(const KinaiyaHostBridge&) = delete;
  KinaiyaHostBridge& operator=(const KinaiyaHostBridge&) = delete;

  InstallationInspection InspectInstallation();
  LocalHostStatus GetLocalHostStatus();
  StartLocalHostResult StartLocalHost(int timeout_ms = 15000);
  bool StopLocalHost();
  PairLocalDesktopResult PairLocalDesktop();
  IssueOwnerPairingCodeResult IssueOwnerPairingCode();
  CompleteOnboardingResult CompleteOnboarding(bool completed);
  LaunchSetupWizardResult LaunchSetupWizard(const std::string& mode = "wizard",
                                            const std::string& section = "");

 private:
  struct ResolvedInstallContext;

  bool ResolveKinaiyaRoot(std::wstring& root_out) const;
  bool ResolveAppDataDir(std::wstring& app_dir_out) const;
  bool InspectInternal(InstallationInspection& out,
                       ResolvedInstallContext& ctx_out);
  bool ResolveEffectiveConfigViaPython(const ResolvedInstallContext& ctx,
                                       SubsystemTopologyInfo& topology_out,
                                       ServicePortsInfo& ports_out) const;
  bool ProbeServiceHealth(const std::string& service,
                          int port,
                          bool require_identity,
                          std::string* service_reported_out = nullptr) const;
  bool IsPortListening(int port) const;
  bool StopLocalHostLocked();
  bool IssuePairingCodeInternal(const std::string& session_url,
                                const std::wstring& data_dir,
                                std::string& pairing_code_out,
                                int64_t& expires_at_out,
                                HostBridgeError& err_out) const;

  HostBridgeOptions options_;
  mutable std::mutex mu_;
  HANDLE job_handle_ = nullptr;
  HANDLE child_process_ = nullptr;
  DWORD child_pid_ = 0;
  bool owned_by_desktop_ = false;
  bool external_owner_ = false;
  std::optional<std::string> last_error_;
  ServicePortsInfo last_ports_;
  SubsystemTopologyInfo last_topology_;
};

}  // namespace kinaiya::win

#endif  // KINAIYA_HOST_BRIDGE_H_

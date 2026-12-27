#ifndef KINAIYA_DEVICE_CREDENTIAL_H_
#define KINAIYA_DEVICE_CREDENTIAL_H_

#include <cstddef>
#include <optional>
#include <string>
#include <string_view>

namespace kinaiya::win {

inline constexpr size_t kDeviceCredentialMaxBytes = 8192;
inline constexpr wchar_t kDeviceCredentialFileName[] = L"device_credential_v1";
inline constexpr wchar_t kLegacyCredentialTarget[] = L"Kinaiya/DeviceCredential/v1";

struct DeviceCredentialReadResult {
  bool ok = false;
  std::optional<std::string> value;
};

class KinaiyaDeviceCredentialStore {
 public:
  // Uses %LOCALAPPDATA%\Kinaiya\app when base_dir_override is empty.
  explicit KinaiyaDeviceCredentialStore(std::wstring base_dir_override = {});

  std::wstring CredentialFilePath() const;

  // Reads and DPAPI-unprotects the stored credential (or nullopt if absent).
  // Checks legacy CredReadW fallback only if the DPAPI file does not exist.
  DeviceCredentialReadResult Read() const;

  // Validates UTF-8 & <= 8192 bytes, encrypts with current-user DPAPI
  // (CRYPTPROTECT_UI_FORBIDDEN, never CRYPTPROTECT_LOCAL_MACHINE), writes
  // atomically with owner-only SE_DACL_PROTECTED ACL, and reads back to verify.
  bool Write(std::string_view value) const;

  // Deletes the DPAPI credential file and removes any legacy Windows
  // Credential Manager entry (CredDeleteW).
  bool Clear() const;

 private:
  std::wstring base_dir_override_;
  bool ResolvePath(std::wstring& path_out) const;
  DeviceCredentialReadResult ReadFromFile(const std::wstring& path) const;
};

}  // namespace kinaiya::win

#endif  // KINAIYA_DEVICE_CREDENTIAL_H_

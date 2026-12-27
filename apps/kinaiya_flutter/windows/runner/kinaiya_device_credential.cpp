#include "kinaiya_device_credential.h"

#include "kinaiya_win_security.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <wincrypt.h>
#include <wincred.h>

#include <cstring>
#include <vector>

namespace kinaiya::win {

namespace {

// Upper bound for DPAPI-wrapped 8192-byte plaintext (DPAPI adds ~200-300 bytes
// of header/HMAC metadata; cap generously at 64 KiB to prevent oversize reads).
constexpr size_t kMaxSealedBlobBytes = 65536;

bool DpapiProtectCurrentUser(const uint8_t* plain,
                             size_t plain_len,
                             std::vector<uint8_t>& sealed_out) {
  sealed_out.clear();
  if (plain_len > kDeviceCredentialMaxBytes) return false;
  DATA_BLOB in_blob{};
  in_blob.cbData = static_cast<DWORD>(plain_len);
  in_blob.pbData = const_cast<BYTE*>(plain);

  DATA_BLOB out_blob{};
  // Strictly current-user DPAPI: never pass CRYPTPROTECT_LOCAL_MACHINE.
  const DWORD flags = CRYPTPROTECT_UI_FORBIDDEN;
  if (!::CryptProtectData(&in_blob, L"KinaiyaDeviceCredentialV1", nullptr,
                          nullptr, nullptr, flags, &out_blob)) {
    return false;
  }
  if (out_blob.pbData != nullptr && out_blob.cbData > 0) {
    sealed_out.assign(out_blob.pbData, out_blob.pbData + out_blob.cbData);
  }
  if (out_blob.pbData != nullptr) {
    ::SecureZeroMemory(out_blob.pbData, out_blob.cbData);
    ::LocalFree(out_blob.pbData);
  }
  return !sealed_out.empty();
}

bool DpapiUnprotectCurrentUser(const uint8_t* sealed,
                               size_t sealed_len,
                               std::string& plain_out) {
  plain_out.clear();
  if (sealed == nullptr || sealed_len == 0 || sealed_len > kMaxSealedBlobBytes) {
    return false;
  }
  DATA_BLOB in_blob{};
  in_blob.cbData = static_cast<DWORD>(sealed_len);
  in_blob.pbData = const_cast<BYTE*>(sealed);

  DATA_BLOB out_blob{};
  const DWORD flags = CRYPTPROTECT_UI_FORBIDDEN;
  if (!::CryptUnprotectData(&in_blob, nullptr, nullptr, nullptr, nullptr,
                            flags, &out_blob)) {
    return false;
  }
  bool ok = false;
  if (out_blob.pbData != nullptr &&
      out_blob.cbData <= kDeviceCredentialMaxBytes) {
    plain_out.assign(reinterpret_cast<const char*>(out_blob.pbData),
                     out_blob.cbData);
    ok = IsValidStrictUtf8(plain_out);
    if (!ok) {
      ::SecureZeroMemory(plain_out.data(), plain_out.size());
      plain_out.clear();
    }
  }
  if (out_blob.pbData != nullptr) {
    ::SecureZeroMemory(out_blob.pbData, out_blob.cbData);
    ::LocalFree(out_blob.pbData);
  }
  return ok;
}

}  // namespace

KinaiyaDeviceCredentialStore::KinaiyaDeviceCredentialStore(
    std::wstring base_dir_override)
    : base_dir_override_(std::move(base_dir_override)) {}

bool KinaiyaDeviceCredentialStore::ResolvePath(std::wstring& path_out) const {
  std::wstring dir = base_dir_override_;
  if (dir.empty()) {
    if (!DefaultKinaiyaAppDataDir(dir)) return false;
  }
  while (!dir.empty() && (dir.back() == L'\\' || dir.back() == L'/')) {
    dir.pop_back();
  }
  if (dir.empty()) return false;
  path_out = dir + L"\\" + kDeviceCredentialFileName;
  return true;
}

std::wstring KinaiyaDeviceCredentialStore::CredentialFilePath() const {
  std::wstring p;
  ResolvePath(p);
  return p;
}

DeviceCredentialReadResult KinaiyaDeviceCredentialStore::ReadFromFile(
    const std::wstring& path) const {
  std::vector<uint8_t> sealed;
  const ReadFileStatus status =
      ReadOwnerOnlyBytes(path, kMaxSealedBlobBytes, sealed);
  if (status == ReadFileStatus::kNotFound) {
    return {true, std::nullopt};
  }
  if (status != ReadFileStatus::kOk) {
    return {false, std::nullopt};
  }
  std::string plain;
  if (!DpapiUnprotectCurrentUser(sealed.data(), sealed.size(), plain)) {
    return {false, std::nullopt};
  }
  return {true, std::move(plain)};
}

DeviceCredentialReadResult KinaiyaDeviceCredentialStore::Read() const {
  std::wstring path;
  if (!ResolvePath(path)) return {false, std::nullopt};

  DeviceCredentialReadResult file_res = ReadFromFile(path);
  if (!file_res.ok || file_res.value.has_value()) {
    return file_res;
  }

  // Optional legacy Windows Credential Manager fallback only when using the
  // default store (or when no file exists yet).
  if (base_dir_override_.empty()) {
    PCREDENTIALW cred = nullptr;
    if (::CredReadW(kLegacyCredentialTarget, CRED_TYPE_GENERIC, 0, &cred)) {
      bool ok = false;
      std::string value;
      if (cred != nullptr && cred->CredentialBlob != nullptr &&
          cred->CredentialBlobSize <= kDeviceCredentialMaxBytes) {
        value.assign(reinterpret_cast<const char*>(cred->CredentialBlob),
                     cred->CredentialBlobSize);
        ok = IsValidStrictUtf8(value);
        if (!ok) {
          ::SecureZeroMemory(value.data(), value.size());
          value.clear();
        }
      }
      if (cred != nullptr) ::CredFree(cred);
      if (ok) return {true, std::move(value)};
      return {false, std::nullopt};
    }
    DWORD err = ::GetLastError();
    if (err != ERROR_NOT_FOUND) {
      return {false, std::nullopt};
    }
  }

  return {true, std::nullopt};
}

bool KinaiyaDeviceCredentialStore::Write(std::string_view value) const {
  if (value.size() > kDeviceCredentialMaxBytes || !IsValidStrictUtf8(value)) {
    return false;
  }
  std::wstring path;
  if (!ResolvePath(path)) return false;

  std::vector<uint8_t> sealed;
  if (!DpapiProtectCurrentUser(reinterpret_cast<const uint8_t*>(value.data()),
                               value.size(), sealed)) {
    return false;
  }

  if (!AtomicWriteOwnerOnlyBytes(path, sealed.data(), sealed.size())) {
    return false;
  }

  // Immediate readback verification.
  DeviceCredentialReadResult verify = ReadFromFile(path);
  if (!verify.ok || !verify.value.has_value() || *verify.value != value) {
    return false;
  }
  return true;
}

bool KinaiyaDeviceCredentialStore::Clear() const {
  std::wstring path;
  if (!ResolvePath(path)) return false;
  if (!DeleteOwnerFile(path)) return false;

  if (base_dir_override_.empty()) {
    if (!::CredDeleteW(kLegacyCredentialTarget, CRED_TYPE_GENERIC, 0)) {
      DWORD err = ::GetLastError();
      if (err != ERROR_NOT_FOUND) {
        return false;
      }
    }
  }
  return true;
}

}  // namespace kinaiya::win

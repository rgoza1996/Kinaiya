#ifndef KINAIYA_WIN_SECURITY_H_
#define KINAIYA_WIN_SECURITY_H_

#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

namespace kinaiya::win {

// Validates strict UTF-8 (rejects overlong forms, UTF-16 surrogates,
// truncated sequences, and code points above U+10FFFF).
bool IsValidStrictUtf8(std::string_view input);

// UTF-8 <-> UTF-16 conversion using Win32 strict error checking.
bool Utf8ToWide(std::string_view utf8, std::wstring& wide_out);
bool WideToUtf8(std::wstring_view wide, std::string& utf8_out);

// Resolves %LOCALAPPDATA%\Kinaiya\app (with KnownFolder fallback).
bool DefaultKinaiyaAppDataDir(std::wstring& path_out);

// Returns the raw SID bytes of the current process user token.
bool GetCurrentUserSidBytes(std::vector<uint8_t>& sid_out);

// Applies an explicit SE_DACL_PROTECTED owner-only ACL (current user SID only,
// zero inheritance, zero Everyone/Users/ALL APPLICATION PACKAGES) to an open
// handle after rejecting reparse points and (for files) multi-hardlinks.
bool HardenHandleOwnerOnly(HANDLE handle, bool is_dir);

// Verifies an open handle is not a reparse point, has nNumberOfLinks == 1
// (for files), is owned by the current user SID, and has SE_DACL_PROTECTED
// with exactly one ACCESS_ALLOWED_ACE for the current user SID only.
bool VerifyHandleOwnerOnly(HANDLE handle, bool is_dir);

// Creates dir_path (and missing ancestors) and enforces owner-only protected
// ACL on dir_path itself (rejecting any reparse point on dir_path).
bool EnsureOwnerOnlyDirectory(const std::wstring& dir_path);

// Atomically writes bytes to `path` with an owner-only SE_DACL_PROTECTED ACL
// via temp file + FlushFileBuffers + MoveFileExW(MOVEFILE_REPLACE_EXISTING).
bool AtomicWriteOwnerOnlyBytes(const std::wstring& path,
                               const uint8_t* data,
                               size_t size);

enum class ReadFileStatus {
  kOk,
  kNotFound,
  kTooLarge,
  kSecurityError,
  kIoError,
};

// Reads up to `max_bytes` from `path`, verifying non-reparse, single-link,
// and owner-only SE_DACL_PROTECTED ACL before reading.
ReadFileStatus ReadOwnerOnlyBytes(const std::wstring& path,
                                  size_t max_bytes,
                                  std::vector<uint8_t>& out);

// Deletes a regular file (rejecting reparse points) and verifies absence.
bool DeleteOwnerFile(const std::wstring& path);

// Checks whether a path is protected owner-only on disk (helper for tests/audits).
bool VerifyPathOwnerOnly(const std::wstring& path, bool is_dir);

}  // namespace kinaiya::win

#endif  // KINAIYA_WIN_SECURITY_H_

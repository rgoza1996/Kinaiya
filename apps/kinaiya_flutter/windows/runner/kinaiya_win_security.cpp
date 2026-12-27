#include "kinaiya_win_security.h"

#include <aclapi.h>
#include <knownfolders.h>
#include <shlobj.h>

#include <atomic>
#include <cstring>

namespace kinaiya::win {

namespace {

std::atomic<uint64_t> g_temp_seq{0};

bool CreateParentChain(const std::wstring& dir_path) {
  if (dir_path.empty()) return false;
  std::wstring current;
  current.reserve(dir_path.size());

  size_t i = 0;
  // Preserve drive prefix (e.g. C:\)
  if (dir_path.size() >= 3 && dir_path[1] == L':' &&
      (dir_path[2] == L'\\' || dir_path[2] == L'/')) {
    current.assign(dir_path, 0, 3);
    i = 3;
  }
  while (i <= dir_path.size()) {
    size_t next = dir_path.find_first_of(L"\\/", i);
    std::wstring segment = (next == std::wstring::npos)
                               ? dir_path.substr(i)
                               : dir_path.substr(i, next - i);
    if (!segment.empty()) {
      if (!current.empty() && current.back() != L'\\' && current.back() != L'/') {
        current.push_back(L'\\');
      }
      current += segment;
      DWORD attrs = ::GetFileAttributesW(current.c_str());
      if (attrs == INVALID_FILE_ATTRIBUTES) {
        if (!::CreateDirectoryW(current.c_str(), nullptr)) {
          DWORD err = ::GetLastError();
          if (err != ERROR_ALREADY_EXISTS) {
            return false;
          }
        }
      } else {
        if ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 ||
            (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
          return false;
        }
      }
    }
    if (next == std::wstring::npos) break;
    i = next + 1;
  }
  return true;
}

std::wstring ParentDirectoryOf(const std::wstring& path) {
  size_t pos = path.find_last_of(L"\\/");
  if (pos == std::wstring::npos) return L"";
  if (pos == 2 && path.size() >= 3 && path[1] == L':') {
    return path.substr(0, 3);
  }
  return path.substr(0, pos);
}

}  // namespace

bool IsValidStrictUtf8(std::string_view input) {
  size_t i = 0;
  const size_t n = input.size();
  while (i < n) {
    const uint8_t b0 = static_cast<uint8_t>(input[i]);
    if (b0 < 0x80) {
      ++i;
      continue;
    }
    size_t width = 0;
    uint8_t b1_min = 0x80;
    uint8_t b1_max = 0xBF;
    if (b0 >= 0xC2 && b0 <= 0xDF) {
      width = 2;
    } else if (b0 == 0xE0) {
      width = 3;
      b1_min = 0xA0;
    } else if (b0 == 0xED) {
      width = 3;
      b1_max = 0x9F;  // Reject UTF-16 surrogates U+D800..U+DFFF
    } else if ((b0 >= 0xE1 && b0 <= 0xEC) || (b0 >= 0xEE && b0 <= 0xEF)) {
      width = 3;
    } else if (b0 == 0xF0) {
      width = 4;
      b1_min = 0x90;
    } else if (b0 >= 0xF1 && b0 <= 0xF3) {
      width = 4;
    } else if (b0 == 0xF4) {
      width = 4;
      b1_max = 0x8F;  // Cap at U+10FFFF
    } else {
      return false;
    }
    if (i + width > n) return false;
    const uint8_t b1 = static_cast<uint8_t>(input[i + 1]);
    if (b1 < b1_min || b1 > b1_max) return false;
    for (size_t j = 2; j < width; ++j) {
      const uint8_t bj = static_cast<uint8_t>(input[i + j]);
      if (bj < 0x80 || bj > 0xBF) return false;
    }
    i += width;
  }
  return true;
}

bool Utf8ToWide(std::string_view utf8, std::wstring& wide_out) {
  wide_out.clear();
  if (!IsValidStrictUtf8(utf8)) return false;
  if (utf8.empty()) return true;
  if (utf8.size() > static_cast<size_t>(INT_MAX)) return false;
  int len = ::MultiByteToWideChar(
      CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
      static_cast<int>(utf8.size()), nullptr, 0);
  if (len <= 0) return false;
  wide_out.resize(static_cast<size_t>(len));
  int written = ::MultiByteToWideChar(
      CP_UTF8, MB_ERR_INVALID_CHARS, utf8.data(),
      static_cast<int>(utf8.size()), wide_out.data(), len);
  if (written != len) {
    wide_out.clear();
    return false;
  }
  return true;
}

bool WideToUtf8(std::wstring_view wide, std::string& utf8_out) {
  utf8_out.clear();
  if (wide.empty()) return true;
  if (wide.size() > static_cast<size_t>(INT_MAX)) return false;
  int len = ::WideCharToMultiByte(
      CP_UTF8, WC_ERR_INVALID_CHARS, wide.data(),
      static_cast<int>(wide.size()), nullptr, 0, nullptr, nullptr);
  if (len <= 0) return false;
  utf8_out.resize(static_cast<size_t>(len));
  int written = ::WideCharToMultiByte(
      CP_UTF8, WC_ERR_INVALID_CHARS, wide.data(),
      static_cast<int>(wide.size()), utf8_out.data(), len, nullptr, nullptr);
  if (written != len) {
    utf8_out.clear();
    return false;
  }
  return IsValidStrictUtf8(utf8_out);
}

bool DefaultKinaiyaAppDataDir(std::wstring& path_out) {
  path_out.clear();
  DWORD needed = ::GetEnvironmentVariableW(L"LOCALAPPDATA", nullptr, 0);
  std::wstring base;
  if (needed > 1) {
    base.resize(needed - 1);
    DWORD got = ::GetEnvironmentVariableW(L"LOCALAPPDATA", base.data(), needed);
    if (got == 0 || got >= needed) {
      base.clear();
    }
  }
  if (base.empty()) {
    PWSTR known = nullptr;
    HRESULT hr = ::SHGetKnownFolderPath(FOLDERID_LocalAppData, 0, nullptr, &known);
    if (SUCCEEDED(hr) && known != nullptr) {
      base = known;
      ::CoTaskMemFree(known);
    } else {
      if (known != nullptr) ::CoTaskMemFree(known);
      return false;
    }
  }
  while (!base.empty() && (base.back() == L'\\' || base.back() == L'/')) {
    base.pop_back();
  }
  if (base.empty()) return false;
  path_out = base + L"\\Kinaiya\\app";
  return true;
}

bool GetCurrentUserSidBytes(std::vector<uint8_t>& sid_out) {
  sid_out.clear();
  HANDLE token = nullptr;
  if (!::OpenProcessToken(::GetCurrentProcess(), TOKEN_QUERY, &token)) {
    return false;
  }
  DWORD len = 0;
  ::GetTokenInformation(token, TokenUser, nullptr, 0, &len);
  if (len == 0) {
    ::CloseHandle(token);
    return false;
  }
  std::vector<uint8_t> buf(len);
  if (!::GetTokenInformation(token, TokenUser, buf.data(), len, &len)) {
    ::CloseHandle(token);
    return false;
  }
  ::CloseHandle(token);
  const auto* user = reinterpret_cast<const TOKEN_USER*>(buf.data());
  if (user->User.Sid == nullptr || !::IsValidSid(user->User.Sid)) {
    return false;
  }
  DWORD sid_len = ::GetLengthSid(user->User.Sid);
  sid_out.resize(sid_len);
  if (!::CopySid(sid_len, sid_out.data(), user->User.Sid)) {
    sid_out.clear();
    return false;
  }
  return true;
}

bool HardenHandleOwnerOnly(HANDLE handle, bool is_dir) {
  if (handle == nullptr || handle == INVALID_HANDLE_VALUE) return false;

  FILE_ATTRIBUTE_TAG_INFO tag_info{};
  if (!::GetFileInformationByHandleEx(
          handle, FileAttributeTagInfo, &tag_info, sizeof(tag_info))) {
    return false;
  }
  if ((tag_info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
    return false;
  }
  if (is_dir != ((tag_info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0)) {
    return false;
  }
  if (!is_dir) {
    FILE_STANDARD_INFO std_info{};
    if (!::GetFileInformationByHandleEx(
            handle, FileStandardInfo, &std_info, sizeof(std_info))) {
      return false;
    }
    if (std_info.NumberOfLinks != 1 || std_info.DeletePending) {
      return false;
    }
  }

  std::vector<uint8_t> sid_bytes;
  if (!GetCurrentUserSidBytes(sid_bytes)) return false;
  PSID user_sid = sid_bytes.data();

  const DWORD sid_len = ::GetLengthSid(user_sid);
  const DWORD acl_size = static_cast<DWORD>(
      sizeof(ACL) + sizeof(ACCESS_ALLOWED_ACE) - sizeof(DWORD) + sid_len);
  std::vector<uint8_t> acl_buf(acl_size, 0);
  PACL dacl = reinterpret_cast<PACL>(acl_buf.data());
  if (!::InitializeAcl(dacl, acl_size, ACL_REVISION)) {
    return false;
  }
  if (!::AddAccessAllowedAceEx(dacl, ACL_REVISION, 0, FILE_ALL_ACCESS, user_sid)) {
    return false;
  }

  DWORD status = ::SetSecurityInfo(
      handle, SE_FILE_OBJECT,
      OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION |
          PROTECTED_DACL_SECURITY_INFORMATION,
      user_sid, nullptr, dacl, nullptr);
  return status == ERROR_SUCCESS;
}

bool VerifyHandleOwnerOnly(HANDLE handle, bool is_dir) {
  if (handle == nullptr || handle == INVALID_HANDLE_VALUE) return false;

  FILE_ATTRIBUTE_TAG_INFO tag_info{};
  if (!::GetFileInformationByHandleEx(
          handle, FileAttributeTagInfo, &tag_info, sizeof(tag_info))) {
    return false;
  }
  if ((tag_info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
    return false;
  }
  if (is_dir != ((tag_info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0)) {
    return false;
  }
  if (!is_dir) {
    FILE_STANDARD_INFO std_info{};
    if (!::GetFileInformationByHandleEx(
            handle, FileStandardInfo, &std_info, sizeof(std_info))) {
      return false;
    }
    if (std_info.NumberOfLinks != 1 || std_info.DeletePending) {
      return false;
    }
  }

  std::vector<uint8_t> user_sid_bytes;
  if (!GetCurrentUserSidBytes(user_sid_bytes)) return false;
  PSID user_sid = user_sid_bytes.data();

  PSID owner_sid = nullptr;
  PACL dacl = nullptr;
  PSECURITY_DESCRIPTOR sd = nullptr;
  DWORD status = ::GetSecurityInfo(
      handle, SE_FILE_OBJECT,
      OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
      &owner_sid, nullptr, &dacl, nullptr, &sd);
  if (status != ERROR_SUCCESS || sd == nullptr) {
    if (sd != nullptr) ::LocalFree(sd);
    return false;
  }

  bool ok = false;
  do {
    if (owner_sid == nullptr || !::EqualSid(owner_sid, user_sid)) break;
    SECURITY_DESCRIPTOR_CONTROL control = 0;
    DWORD revision = 0;
    if (!::GetSecurityDescriptorControl(sd, &control, &revision)) break;
    if ((control & SE_DACL_PRESENT) == 0 ||
        (control & SE_DACL_PROTECTED) == 0) {
      break;
    }
    if (dacl == nullptr) break;
    ACL_SIZE_INFORMATION acl_info{};
    if (!::GetAclInformation(
            dacl, &acl_info, sizeof(acl_info), AclSizeInformation)) {
      break;
    }
    if (acl_info.AceCount != 1) break;
    LPVOID ace_ptr = nullptr;
    if (!::GetAce(dacl, 0, &ace_ptr) || ace_ptr == nullptr) break;
    const auto* header = reinterpret_cast<const ACE_HEADER*>(ace_ptr);
    if (header->AceType != ACCESS_ALLOWED_ACE_TYPE || header->AceFlags != 0) {
      break;
    }
    const auto* allowed = reinterpret_cast<const ACCESS_ALLOWED_ACE*>(ace_ptr);
    PSID ace_sid = const_cast<DWORD*>(&allowed->SidStart);
    if (!::IsValidSid(ace_sid) || !::EqualSid(ace_sid, user_sid)) {
      break;
    }
    ok = true;
  } while (false);

  ::LocalFree(sd);
  return ok;
}

bool EnsureOwnerOnlyDirectory(const std::wstring& dir_path) {
  if (!CreateParentChain(dir_path)) return false;
  HANDLE h = ::CreateFileW(
      dir_path.c_str(),
      READ_CONTROL | WRITE_DAC | WRITE_OWNER | FILE_READ_ATTRIBUTES,
      FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
      nullptr, OPEN_EXISTING,
      FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) return false;
  bool ok = HardenHandleOwnerOnly(h, true) && VerifyHandleOwnerOnly(h, true);
  ::CloseHandle(h);
  return ok;
}

bool AtomicWriteOwnerOnlyBytes(const std::wstring& path,
                               const uint8_t* data,
                               size_t size) {
  if (path.empty() || (size > 0 && data == nullptr)) return false;
  std::wstring dir = ParentDirectoryOf(path);
  if (dir.empty() || !EnsureOwnerOnlyDirectory(dir)) return false;

  const uint64_t seq = g_temp_seq.fetch_add(1, std::memory_order_relaxed);
  const std::wstring tmp_path =
      path + L".tmp." + std::to_wstring(::GetCurrentProcessId()) + L"." +
      std::to_wstring(seq);

  HANDLE h = ::CreateFileW(
      tmp_path.c_str(),
      GENERIC_WRITE | READ_CONTROL | WRITE_DAC | WRITE_OWNER,
      0, nullptr, CREATE_NEW,
      FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) return false;

  bool ok = HardenHandleOwnerOnly(h, false);
  if (ok) {
    size_t offset = 0;
    while (offset < size) {
      const size_t remaining = size - offset;
      const DWORD chunk = remaining > 0x40000000ULL
                              ? 0x40000000UL
                              : static_cast<DWORD>(remaining);
      DWORD written = 0;
      if (!::WriteFile(h, data + offset, chunk, &written, nullptr) ||
          written == 0) {
        ok = false;
        break;
      }
      offset += written;
    }
  }
  if (ok && !::FlushFileBuffers(h)) {
    ok = false;
  }
  ::CloseHandle(h);

  if (!ok) {
    ::DeleteFileW(tmp_path.c_str());
    return false;
  }

  // If destination exists as a reparse point or multi-link file, refuse overwrite.
  DWORD dst_attrs = ::GetFileAttributesW(path.c_str());
  if (dst_attrs != INVALID_FILE_ATTRIBUTES &&
      ((dst_attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 ||
       (dst_attrs & FILE_ATTRIBUTE_DIRECTORY) != 0)) {
    ::DeleteFileW(tmp_path.c_str());
    return false;
  }

  if (!::MoveFileExW(tmp_path.c_str(), path.c_str(),
                     MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
    ::DeleteFileW(tmp_path.c_str());
    return false;
  }

  // Verify final committed file holds owner-only protected ACL.
  HANDLE final_h = ::CreateFileW(
      path.c_str(), READ_CONTROL | FILE_READ_ATTRIBUTES,
      FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
      OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (final_h == INVALID_HANDLE_VALUE) return false;
  bool verified = VerifyHandleOwnerOnly(final_h, false);
  ::CloseHandle(final_h);
  return verified;
}

ReadFileStatus ReadOwnerOnlyBytes(const std::wstring& path,
                                  size_t max_bytes,
                                  std::vector<uint8_t>& out) {
  out.clear();
  if (path.empty()) return ReadFileStatus::kIoError;
  HANDLE h = ::CreateFileW(
      path.c_str(), GENERIC_READ | READ_CONTROL,
      FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
      OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) {
    DWORD err = ::GetLastError();
    if (err == ERROR_FILE_NOT_FOUND || err == ERROR_PATH_NOT_FOUND) {
      return ReadFileStatus::kNotFound;
    }
    return ReadFileStatus::kIoError;
  }

  if (!VerifyHandleOwnerOnly(h, false)) {
    ::CloseHandle(h);
    return ReadFileStatus::kSecurityError;
  }

  LARGE_INTEGER file_size{};
  if (!::GetFileSizeEx(h, &file_size) || file_size.QuadPart < 0) {
    ::CloseHandle(h);
    return ReadFileStatus::kIoError;
  }
  if (static_cast<uint64_t>(file_size.QuadPart) > max_bytes) {
    ::CloseHandle(h);
    return ReadFileStatus::kTooLarge;
  }

  out.reserve(static_cast<size_t>(file_size.QuadPart));
  std::vector<uint8_t> buf(65536);
  while (true) {
    DWORD got = 0;
    if (!::ReadFile(h, buf.data(), static_cast<DWORD>(buf.size()), &got,
                    nullptr)) {
      ::CloseHandle(h);
      out.clear();
      return ReadFileStatus::kIoError;
    }
    if (got == 0) break;
    if (out.size() + got > max_bytes) {
      ::CloseHandle(h);
      out.clear();
      return ReadFileStatus::kTooLarge;
    }
    out.insert(out.end(), buf.begin(), buf.begin() + got);
  }
  ::CloseHandle(h);
  return ReadFileStatus::kOk;
}

bool DeleteOwnerFile(const std::wstring& path) {
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) {
    DWORD err = ::GetLastError();
    return err == ERROR_FILE_NOT_FOUND || err == ERROR_PATH_NOT_FOUND;
  }
  if ((attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 ||
      (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0) {
    return false;
  }
  if (!::DeleteFileW(path.c_str())) {
    DWORD err = ::GetLastError();
    return err == ERROR_FILE_NOT_FOUND;
  }
  return ::GetFileAttributesW(path.c_str()) == INVALID_FILE_ATTRIBUTES;
}

bool VerifyPathOwnerOnly(const std::wstring& path, bool is_dir) {
  DWORD flags = FILE_FLAG_OPEN_REPARSE_POINT;
  if (is_dir) flags |= FILE_FLAG_BACKUP_SEMANTICS;
  HANDLE h = ::CreateFileW(
      path.c_str(), READ_CONTROL | FILE_READ_ATTRIBUTES,
      FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
      OPEN_EXISTING, flags, nullptr);
  if (h == INVALID_HANDLE_VALUE) return false;
  bool ok = VerifyHandleOwnerOnly(h, is_dir);
  ::CloseHandle(h);
  return ok;
}

}  // namespace kinaiya::win

#include "setup_preflight.h"

#include "kinaiya_win_security.h"
#include "setup_json.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <aclapi.h>
#include <bcrypt.h>
#include <knownfolders.h>
#include <sddl.h>
#include <shlobj.h>
#include <userenv.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cstdio>
#include <cstring>
#include <unordered_set>
#include <vector>

namespace kinaiya::setup {

namespace {

std::wstring ToLowerWide(std::wstring_view s) {
  std::wstring out;
  out.reserve(s.size());
  for (wchar_t c : s) {
    if (c >= L'A' && c <= L'Z') {
      out.push_back(static_cast<wchar_t>(c - L'A' + L'a'));
    } else {
      out.push_back(c);
    }
  }
  return out;
}

std::wstring TrimTrailingSlashes(std::wstring s) {
  while (s.size() > 3 && (s.back() == L'\\' || s.back() == L'/')) {
    s.pop_back();
  }
  return s;
}

bool GetEnvWide(const wchar_t* name, std::wstring& out) {
  out.clear();
  DWORD needed = ::GetEnvironmentVariableW(name, nullptr, 0);
  if (needed <= 1) return false;
  out.resize(needed - 1);
  DWORD got = ::GetEnvironmentVariableW(name, out.data(), needed);
  if (got == 0 || got >= needed) {
    out.clear();
    return false;
  }
  return true;
}

bool IsReparsePointPath(const std::wstring& path) {
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
}

bool HasReparsePointAncestor(const std::wstring& full_path,
                             std::wstring& bad_path_out) {
  std::wstring cur = TrimTrailingSlashes(full_path);
  while (!cur.empty()) {
    if (IsReparsePointPath(cur)) {
      bad_path_out = cur;
      return true;
    }
    if (cur.size() <= 3 && cur[1] == L':') break;
    size_t pos = cur.find_last_of(L"\\/");
    if (pos == std::wstring::npos) break;
    if (pos == 2 && cur[1] == L':') {
      cur = cur.substr(0, 3);
    } else {
      cur = cur.substr(0, pos);
    }
  }
  return false;
}

bool ContainsWindowsAppsSegment(const std::wstring& path) {
  std::wstring low = ToLowerWide(path);
  return low.find(L"\\windowsapps\\") != std::wstring::npos ||
         low.find(L"/windowsapps/") != std::wstring::npos ||
         (low.size() >= 12 && low.substr(low.size() - 12) == L"\\windowsapps");
}

std::wstring ParentDirOf(const std::wstring& path) {
  size_t pos = path.find_last_of(L"\\/");
  if (pos == std::wstring::npos) return L"";
  if (pos == 2 && path.size() >= 3 && path[1] == L':') {
    return path.substr(0, 3);
  }
  return path.substr(0, pos);
}

std::wstring QuoteArg(const std::wstring& arg) {
  std::wstring out = L"\"";
  size_t backslashes = 0;
  for (wchar_t c : arg) {
    if (c == L'\\') {
      ++backslashes;
    } else if (c == L'"') {
      out.append(backslashes * 2 + 1, L'\\');
      out.push_back(L'"');
      backslashes = 0;
    } else {
      out.append(backslashes, L'\\');
      out.push_back(c);
      backslashes = 0;
    }
  }
  out.append(backslashes * 2, L'\\');
  out.push_back(L'"');
  return out;
}

bool RunSimpleHiddenProcess(const std::wstring& exe,
                            const std::vector<std::wstring>& args,
                            std::string& stdout_out,
                            DWORD& exit_code_out,
                            DWORD timeout_ms = 10000) {
  stdout_out.clear();
  exit_code_out = 1;

  SECURITY_ATTRIBUTES sa{};
  sa.nLength = sizeof(sa);
  sa.bInheritHandle = TRUE;

  HANDLE out_r = nullptr;
  HANDLE out_w = nullptr;
  if (!::CreatePipe(&out_r, &out_w, &sa, 0)) return false;
  ::SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0);

  HANDLE nul_in = ::CreateFileW(L"NUL", GENERIC_READ,
                                FILE_SHARE_READ | FILE_SHARE_WRITE, &sa,
                                OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);

  std::wstring cmdline = QuoteArg(exe);
  for (const auto& a : args) {
    cmdline.push_back(L' ');
    cmdline += QuoteArg(a);
  }

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  si.dwFlags = STARTF_USESTDHANDLES;
  si.hStdInput = (nul_in != INVALID_HANDLE_VALUE) ? nul_in : nullptr;
  si.hStdOutput = out_w;
  si.hStdError = out_w;

  PROCESS_INFORMATION pi{};
  BOOL ok = ::CreateProcessW(
      exe.c_str(), cmdline.data(), nullptr, nullptr, TRUE,
      CREATE_NO_WINDOW, nullptr, nullptr, &si, &pi);
  ::CloseHandle(out_w);
  if (nul_in != INVALID_HANDLE_VALUE) ::CloseHandle(nul_in);

  if (!ok) {
    ::CloseHandle(out_r);
    return false;
  }

  ::CloseHandle(pi.hThread);
  std::array<char, 4096> buf{};
  DWORD nread = 0;
  while (stdout_out.size() < 32768 &&
         ::ReadFile(out_r, buf.data(), static_cast<DWORD>(buf.size()), &nread, nullptr) &&
         nread > 0) {
    stdout_out.append(buf.data(), nread);
  }
  ::CloseHandle(out_r);

  DWORD wait_rc = ::WaitForSingleObject(pi.hProcess, timeout_ms);
  if (wait_rc != WAIT_OBJECT_0) {
    ::TerminateProcess(pi.hProcess, 1);
    ::CloseHandle(pi.hProcess);
    return false;
  }
  ::GetExitCodeProcess(pi.hProcess, &exit_code_out);
  ::CloseHandle(pi.hProcess);
  return true;
}

bool ValidatePythonCandidatePath(const std::wstring& cand_raw,
                                 PythonCandidate& out) {
  if (cand_raw.empty()) return false;
  if (ContainsWindowsAppsSegment(cand_raw)) return false;

  std::wstring full(32768, L'\0');
  DWORD len = ::GetFullPathNameW(cand_raw.c_str(),
                                 static_cast<DWORD>(full.size()),
                                 full.data(), nullptr);
  if (len == 0 || len >= full.size()) return false;
  full.resize(len);

  if (ContainsWindowsAppsSegment(full)) return false;

  DWORD attrs = ::GetFileAttributesW(full.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES ||
      (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0 ||
      (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
    return false;
  }
  std::wstring bad_anc;
  if (HasReparsePointAncestor(full, bad_anc)) return false;

  static const wchar_t kProbeCode[] =
      L"import json, platform, sys, venv, ensurepip; "
      L"print(json.dumps(dict(ver=list(sys.version_info[:2]), "
      L"machine=platform.machine(), exe=sys.executable, "
      L"base=sys.base_prefix, prefix=sys.prefix)))";

  std::string raw_out;
  DWORD exit_code = 1;
  if (!RunSimpleHiddenProcess(full, {L"-I", L"-c", kProbeCode}, raw_out, exit_code)) {
    return false;
  }
  if (exit_code != 0) return false;
  while (!raw_out.empty() &&
         (raw_out.back() == '\r' || raw_out.back() == '\n' || raw_out.back() == ' ')) {
    raw_out.pop_back();
  }
  JsonParseResult parsed = ParseStrictJson(raw_out, 16384, 8);
  if (!parsed.ok || !parsed.value.is_object()) return false;

  const JsonValue* ver = parsed.value.Find("ver");
  if (ver == nullptr || !ver->is_array() || ver->as_array().size() < 2) return false;
  int64_t major = ver->as_array()[0].as_int(-1);
  int64_t minor = ver->as_array()[1].as_int(-1);
  if (major != 3 || minor < 11 || minor > 14) return false;

  std::string machine = parsed.value.GetString("machine");
  std::string machine_low;
  for (unsigned char c : machine) {
    machine_low.push_back(static_cast<char>(std::tolower(c)));
  }
  if (machine_low != "amd64" && machine_low != "x86_64") return false;

  std::wstring exe_w;
  std::wstring base_w;
  std::wstring prefix_w;
  if (!kinaiya::win::Utf8ToWide(parsed.value.GetString("exe"), exe_w) ||
      !kinaiya::win::Utf8ToWide(parsed.value.GetString("base"), base_w) ||
      !kinaiya::win::Utf8ToWide(parsed.value.GetString("prefix"), prefix_w)) {
    return false;
  }
  if (exe_w.empty() || ContainsWindowsAppsSegment(exe_w) ||
      HasReparsePointAncestor(exe_w, bad_anc)) {
    return false;
  }

  out.executable = exe_w;
  out.base_prefix = base_w;
  out.prefix = prefix_w;
  out.version = std::to_string(major) + "." + std::to_string(minor);
  out.machine = machine;
  return true;
}

std::wstring Sha256Hex12(const std::wstring& text) {
  std::string utf8;
  kinaiya::win::WideToUtf8(text, utf8);

  BCRYPT_ALG_HANDLE alg = nullptr;
  BCRYPT_HASH_HANDLE hash = nullptr;
  std::array<uint8_t, 32> digest{};
  if (::BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, nullptr, 0) == 0) {
    if (::BCryptCreateHash(alg, &hash, nullptr, 0, nullptr, 0, 0) == 0) {
      ::BCryptHashData(hash, reinterpret_cast<PUCHAR>(const_cast<char*>(utf8.data())),
                       static_cast<ULONG>(utf8.size()), 0);
      ::BCryptFinishHash(hash, digest.data(), static_cast<ULONG>(digest.size()), 0);
      ::BCryptDestroyHash(hash);
    }
    ::BCryptCloseAlgorithmProvider(alg, 0);
  }
  static constexpr wchar_t kHex[] = L"0123456789abcdef";
  std::wstring out;
  for (size_t i = 0; i < 6; ++i) {
    out.push_back(kHex[(digest[i] >> 4) & 0xF]);
    out.push_back(kHex[digest[i] & 0xF]);
  }
  return out;
}

std::wstring RandomHex12() {
  uint8_t bytes[6]{};
  ::BCryptGenRandom(nullptr, bytes, sizeof(bytes), BCRYPT_USE_SYSTEM_PREFERRED_RNG);
  static constexpr wchar_t kHex[] = L"0123456789abcdef";
  std::wstring out;
  for (uint8_t b : bytes) {
    out.push_back(kHex[(b >> 4) & 0xF]);
    out.push_back(kHex[b & 0xF]);
  }
  return out;
}

struct AclMutexLock {
  HANDLE mutex = nullptr;
  bool locked = false;
  explicit AclMutexLock(const std::wstring& path) {
    std::wstring norm = ToLowerWide(path);
    std::wstring name = L"Local\\KinaiyaACL_" + Sha256Hex12(norm);
    mutex = ::CreateMutexW(nullptr, FALSE, name.c_str());
    if (mutex != nullptr) {
      DWORD rc = ::WaitForSingleObject(mutex, INFINITE);
      locked = (rc == WAIT_OBJECT_0 || rc == WAIT_ABANDONED);
    }
  }
  ~AclMutexLock() {
    if (mutex != nullptr) {
      if (locked) ::ReleaseMutex(mutex);
      ::CloseHandle(mutex);
    }
  }
};

bool IsProtectedSystemTree(const std::wstring& path) {
  std::wstring norm = TrimTrailingSlashes(ToLowerWide(path));
  const wchar_t* vars[] = {L"SystemRoot", L"ProgramFiles", L"ProgramFiles(x86)", L"ProgramData"};
  for (const wchar_t* v : vars) {
    std::wstring val;
    if (GetEnvWide(v, val)) {
      std::wstring t = TrimTrailingSlashes(ToLowerWide(val));
      if (norm == t || norm.rfind(t + L"\\", 0) == 0) return true;
    }
  }
  return false;
}

bool GrantAppContainerRx(const std::wstring& path, PSID ac_sid) {
  if (path.empty() || IsProtectedSystemTree(path)) return false;
  AclMutexLock lock(path);

  PACL old_dacl = nullptr;
  PSECURITY_DESCRIPTOR sd = nullptr;
  DWORD rc = ::GetNamedSecurityInfoW(
      const_cast<LPWSTR>(path.c_str()), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
      nullptr, nullptr, &old_dacl, nullptr, &sd);
  if (rc != ERROR_SUCCESS) return false;

  EXPLICIT_ACCESS_W ea{};
  ea.grfAccessPermissions = FILE_GENERIC_READ | FILE_GENERIC_EXECUTE;
  ea.grfAccessMode = GRANT_ACCESS;
  ea.grfInheritance = OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE;
  ea.Trustee.TrusteeForm = TRUSTEE_IS_SID;
  ea.Trustee.TrusteeType = TRUSTEE_IS_USER;
  ea.Trustee.ptstrName = reinterpret_cast<LPWSTR>(ac_sid);

  PACL new_dacl = nullptr;
  DWORD rc2 = ::SetEntriesInAclW(1, &ea, old_dacl, &new_dacl);
  bool ok = false;
  if (rc2 == ERROR_SUCCESS && new_dacl != nullptr) {
    ok = (::SetNamedSecurityInfoW(
              const_cast<LPWSTR>(path.c_str()), SE_FILE_OBJECT,
              DACL_SECURITY_INFORMATION, nullptr, nullptr, new_dacl, nullptr) ==
          ERROR_SUCCESS);
    ::LocalFree(new_dacl);
  }
  if (sd != nullptr) ::LocalFree(sd);
  return ok;
}

bool GrantAppContainerRw(const std::wstring& path, PSID ac_sid) {
  if (path.empty() || IsProtectedSystemTree(path)) return false;
  AclMutexLock lock(path);

  PACL old_dacl = nullptr;
  PSECURITY_DESCRIPTOR sd = nullptr;
  DWORD rc = ::GetNamedSecurityInfoW(
      const_cast<LPWSTR>(path.c_str()), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
      nullptr, nullptr, &old_dacl, nullptr, &sd);
  if (rc != ERROR_SUCCESS) return false;

  EXPLICIT_ACCESS_W ea{};
  ea.grfAccessPermissions =
      FILE_GENERIC_READ | FILE_GENERIC_WRITE | FILE_GENERIC_EXECUTE | DELETE;
  ea.grfAccessMode = GRANT_ACCESS;
  ea.grfInheritance = OBJECT_INHERIT_ACE | CONTAINER_INHERIT_ACE;
  ea.Trustee.TrusteeForm = TRUSTEE_IS_SID;
  ea.Trustee.TrusteeType = TRUSTEE_IS_USER;
  ea.Trustee.ptstrName = reinterpret_cast<LPWSTR>(ac_sid);

  PACL new_dacl = nullptr;
  DWORD rc2 = ::SetEntriesInAclW(1, &ea, old_dacl, &new_dacl);
  bool ok = false;
  if (rc2 == ERROR_SUCCESS && new_dacl != nullptr) {
    ok = (::SetNamedSecurityInfoW(
              const_cast<LPWSTR>(path.c_str()), SE_FILE_OBJECT,
              DACL_SECURITY_INFORMATION, nullptr, nullptr, new_dacl, nullptr) ==
          ERROR_SUCCESS);
    ::LocalFree(new_dacl);
  }
  if (sd != nullptr) ::LocalFree(sd);
  return ok;
}

void RevokeAppContainerAccess(const std::wstring& path, PSID ac_sid) {
  if (path.empty()) return;
  AclMutexLock lock(path);

  PACL old_dacl = nullptr;
  PSECURITY_DESCRIPTOR sd = nullptr;
  DWORD rc = ::GetNamedSecurityInfoW(
      const_cast<LPWSTR>(path.c_str()), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
      nullptr, nullptr, &old_dacl, nullptr, &sd);
  if (rc != ERROR_SUCCESS) return;

  EXPLICIT_ACCESS_W ea{};
  ea.grfAccessPermissions = 0;
  ea.grfAccessMode = REVOKE_ACCESS;
  ea.grfInheritance = 0;
  ea.Trustee.TrusteeForm = TRUSTEE_IS_SID;
  ea.Trustee.TrusteeType = TRUSTEE_IS_USER;
  ea.Trustee.ptstrName = reinterpret_cast<LPWSTR>(ac_sid);

  PACL new_dacl = nullptr;
  if (::SetEntriesInAclW(1, &ea, old_dacl, &new_dacl) == ERROR_SUCCESS &&
      new_dacl != nullptr) {
    ::SetNamedSecurityInfoW(
        const_cast<LPWSTR>(path.c_str()), SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION, nullptr, nullptr, new_dacl, nullptr);
    ::LocalFree(new_dacl);
  }
  if (sd != nullptr) ::LocalFree(sd);
}

bool RunInAppContainer(PSID ac_sid,
                       const std::wstring& exe,
                       const std::vector<std::wstring>& args,
                       const std::wstring& cwd,
                       const std::wstring& env_block,
                       DWORD& exit_code_out,
                       std::string& output_out) {
  exit_code_out = 1;
  output_out.clear();

  SECURITY_ATTRIBUTES sa{};
  sa.nLength = sizeof(sa);
  sa.bInheritHandle = TRUE;
  HANDLE out_r = nullptr;
  HANDLE out_w = nullptr;
  if (!::CreatePipe(&out_r, &out_w, &sa, 0)) return false;
  ::SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0);

  HANDLE nul_in = ::CreateFileW(
      L"NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa,
      OPEN_EXISTING, 0, nullptr);
  if (nul_in == INVALID_HANDLE_VALUE || nul_in == nullptr) {
    ::CloseHandle(out_r);
    ::CloseHandle(out_w);
    return false;
  }

  HANDLE job = ::CreateJobObjectW(nullptr, nullptr);
  if (job == nullptr) {
    ::CloseHandle(nul_in);
    ::CloseHandle(out_r);
    ::CloseHandle(out_w);
    return false;
  }
  JOBOBJECT_EXTENDED_LIMIT_INFORMATION jeli{};
  jeli.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
  ::SetInformationJobObject(job, JobObjectExtendedLimitInformation, &jeli, sizeof(jeli));

  SIZE_T attr_size = 0;
  ::InitializeProcThreadAttributeList(nullptr, 2, 0, &attr_size);
  std::vector<uint8_t> attr_buf(attr_size);
  LPPROC_THREAD_ATTRIBUTE_LIST attr_list =
      reinterpret_cast<LPPROC_THREAD_ATTRIBUTE_LIST>(attr_buf.data());
  if (!::InitializeProcThreadAttributeList(attr_list, 2, 0, &attr_size)) {
    ::CloseHandle(job);
    ::CloseHandle(nul_in);
    ::CloseHandle(out_r);
    ::CloseHandle(out_w);
    return false;
  }

  SECURITY_CAPABILITIES sec_cap{};
  sec_cap.AppContainerSid = ac_sid;
  sec_cap.Capabilities = nullptr;
  sec_cap.CapabilityCount = 0;
  sec_cap.Reserved = 0;
  HANDLE inherited_handles[2] = {nul_in, out_w};
  if (!::UpdateProcThreadAttribute(attr_list, 0,
                                   PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                                   &sec_cap, sizeof(sec_cap), nullptr, nullptr) ||
      !::UpdateProcThreadAttribute(attr_list, 0,
                                   PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                   inherited_handles, sizeof(inherited_handles),
                                   nullptr, nullptr)) {
    ::DeleteProcThreadAttributeList(attr_list);
    ::CloseHandle(job);
    ::CloseHandle(nul_in);
    ::CloseHandle(out_r);
    ::CloseHandle(out_w);
    return false;
  }

  STARTUPINFOEXW si{};
  si.StartupInfo.cb = sizeof(si);
  si.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
  si.StartupInfo.hStdInput = nul_in;
  si.StartupInfo.hStdOutput = out_w;
  si.StartupInfo.hStdError = out_w;
  si.lpAttributeList = attr_list;

  std::wstring cmdline = QuoteArg(exe);
  for (const auto& a : args) {
    cmdline.push_back(L' ');
    cmdline += QuoteArg(a);
  }

  PROCESS_INFORMATION pi{};
  BOOL ok = ::CreateProcessW(
      nullptr, cmdline.data(), nullptr, nullptr, TRUE,
      EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT,
      const_cast<LPWSTR>(env_block.data()), cwd.c_str(), &si.StartupInfo, &pi);
  ::CloseHandle(nul_in);
  ::CloseHandle(out_w);

  if (!ok) {
    ::DeleteProcThreadAttributeList(attr_list);
    ::CloseHandle(out_r);
    ::TerminateJobObject(job, 1);
    ::CloseHandle(job);
    return false;
  }

  ::AssignProcessToJobObject(job, pi.hProcess);
  ::CloseHandle(pi.hThread);

  std::array<char, 4096> buf{};
  DWORD nread = 0;
  while (output_out.size() < 32768 &&
         ::ReadFile(out_r, buf.data(), static_cast<DWORD>(buf.size()), &nread, nullptr) &&
         nread > 0) {
    output_out.append(buf.data(), nread);
  }
  ::CloseHandle(out_r);

  DWORD wait_rc = ::WaitForSingleObject(pi.hProcess, 15000);
  if (wait_rc != WAIT_OBJECT_0) {
    ::TerminateProcess(pi.hProcess, 1);
    ::CloseHandle(pi.hProcess);
    ::DeleteProcThreadAttributeList(attr_list);
    ::TerminateJobObject(job, 1);
    ::CloseHandle(job);
    return false;
  }
  ::GetExitCodeProcess(pi.hProcess, &exit_code_out);
  ::CloseHandle(pi.hProcess);
  ::DeleteProcThreadAttributeList(attr_list);
  ::TerminateJobObject(job, 1);
  ::CloseHandle(job);
  return true;
}

void RemoveDirectoryTreeBestEffort(const std::wstring& dir) {
  WIN32_FIND_DATAW ffd{};
  HANDLE h = ::FindFirstFileW((dir + L"\\*").c_str(), &ffd);
  if (h != INVALID_HANDLE_VALUE) {
    do {
      if (std::wcscmp(ffd.cFileName, L".") == 0 ||
          std::wcscmp(ffd.cFileName, L"..") == 0) {
        continue;
      }
      std::wstring child = dir + L"\\" + ffd.cFileName;
      if ((ffd.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
        if ((ffd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
          ::RemoveDirectoryW(child.c_str());
        } else {
          ::DeleteFileW(child.c_str());
        }
      } else if ((ffd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
        RemoveDirectoryTreeBestEffort(child);
      } else {
        ::SetFileAttributesW(child.c_str(), FILE_ATTRIBUTE_NORMAL);
        ::DeleteFileW(child.c_str());
      }
    } while (::FindNextFileW(h, &ffd));
    ::FindClose(h);
  }
  ::RemoveDirectoryW(dir.c_str());
}

}  // namespace

bool IsProcessElevatedOrAdmin(std::string& reason_out) {
  reason_out.clear();

  HANDLE token = nullptr;
  if (!::OpenProcessToken(::GetCurrentProcess(), TOKEN_QUERY, &token)) {
    reason_out = "Failed querying current process token (fail-closed)";
    return true;
  }
  TOKEN_ELEVATION elev{};
  DWORD ret_len = 0;
  BOOL got_elev = ::GetTokenInformation(token, TokenElevation, &elev, sizeof(elev), &ret_len);
  ::CloseHandle(token);
  if (!got_elev) {
    reason_out = "Failed querying TokenElevation (fail-closed)";
    return true;
  }
  if (elev.TokenIsElevated != 0) {
    reason_out = "Process is running elevated; run Kinaiya setup as a standard unprivileged user.";
    return true;
  }

  PSID admin_sid = nullptr;
  if (!::ConvertStringSidToSidW(L"S-1-5-32-544", &admin_sid) || admin_sid == nullptr) {
    reason_out = "Failed constructing Builtin Administrators SID (fail-closed)";
    return true;
  }
  BOOL is_member = FALSE;
  BOOL ok_check = ::CheckTokenMembership(nullptr, admin_sid, &is_member);
  ::LocalFree(admin_sid);
  if (!ok_check) {
    reason_out = "Failed checking Builtin Administrators token membership (fail-closed)";
    return true;
  }
  if (is_member) {
    reason_out = "Active Administrator token detected; run Kinaiya setup as a standard unprivileged user.";
    return true;
  }
  return false;
}

bool CheckWindows11X64(uint32_t& build_out,
                       std::string& arch_out,
                       std::string& error_out) {
  build_out = 0;
  arch_out.clear();
  error_out.clear();

  HMODULE ntdll = ::GetModuleHandleW(L"ntdll.dll");
  if (ntdll == nullptr) {
    error_out = "Unable to inspect Windows OS version";
    return false;
  }
  using RtlGetVersionFn = LONG(WINAPI*)(OSVERSIONINFOW*);
  auto rtl_get_version = reinterpret_cast<RtlGetVersionFn>(
      reinterpret_cast<void*>(::GetProcAddress(ntdll, "RtlGetVersion")));
  if (rtl_get_version == nullptr) {
    error_out = "RtlGetVersion unavailable";
    return false;
  }
  OSVERSIONINFOW ovi{};
  ovi.dwOSVersionInfoSize = sizeof(ovi);
  if (rtl_get_version(&ovi) != 0) {
    error_out = "Failed querying Windows OS build";
    return false;
  }
  build_out = ovi.dwBuildNumber;
  if (ovi.dwMajorVersion < 10 || build_out < kMinWindowsBuild) {
    error_out = "Out-of-date system blocker: Windows 11 (Build >= 22000) is required; detected build " +
                std::to_string(build_out) + ".";
    return false;
  }

  SYSTEM_INFO si{};
  ::GetNativeSystemInfo(&si);
  bool is_amd64 = (si.wProcessorArchitecture == PROCESSOR_ARCHITECTURE_AMD64);

  HMODULE k32 = ::GetModuleHandleW(L"kernel32.dll");
  if (k32 != nullptr) {
    using IsWow64Process2Fn = BOOL(WINAPI*)(HANDLE, USHORT*, USHORT*);
    auto fn = reinterpret_cast<IsWow64Process2Fn>(
        reinterpret_cast<void*>(::GetProcAddress(k32, "IsWow64Process2")));
    if (fn != nullptr) {
      USHORT proc_machine = 0;
      USHORT native_machine = 0;
      if (fn(::GetCurrentProcess(), &proc_machine, &native_machine)) {
        if (native_machine != IMAGE_FILE_MACHINE_AMD64 ||
            proc_machine != IMAGE_FILE_MACHINE_UNKNOWN) {
          is_amd64 = false;
        }
      }
    }
  }

  if (!is_amd64) {
    arch_out = "unsupported";
    error_out = "Unsupported architecture; Kinaiya requires Windows 11 x86_64 (AMD64).";
    return false;
  }
  arch_out = "AMD64";
  return true;
}

bool DefaultLayout(InstallLayout& out, std::string& error_out) {
  error_out.clear();
  std::wstring local_app;
  if (!GetEnvWide(L"LOCALAPPDATA", local_app)) {
    PWSTR known = nullptr;
    if (SUCCEEDED(::SHGetKnownFolderPath(FOLDERID_LocalAppData, 0, nullptr, &known)) &&
        known != nullptr) {
      local_app = known;
      ::CoTaskMemFree(known);
    } else {
      if (known != nullptr) ::CoTaskMemFree(known);
      error_out = "Failed resolving LOCALAPPDATA directory";
      return false;
    }
  }
  local_app = TrimTrailingSlashes(local_app);

  std::wstring user_prof;
  if (!GetEnvWide(L"USERPROFILE", user_prof)) {
    PWSTR known = nullptr;
    if (SUCCEEDED(::SHGetKnownFolderPath(FOLDERID_Profile, 0, nullptr, &known)) &&
        known != nullptr) {
      user_prof = known;
      ::CoTaskMemFree(known);
    } else {
      if (known != nullptr) ::CoTaskMemFree(known);
      error_out = "Failed resolving USERPROFILE directory";
      return false;
    }
  }
  user_prof = TrimTrailingSlashes(user_prof);

  std::wstring root = local_app + L"\\Kinaiya";
  out.install = root + L"\\install";
  out.data = root + L"\\data";
  out.config = root + L"\\config\\config.json";
  out.workspace = user_prof + L"\\Kinaiya Workspace";
  out.cache = root + L"\\cache";
  out.bin = root + L"\\bin";
  return true;
}

bool ValidateSafeLocalDirectoryPath(const std::wstring& path,
                                    std::wstring& normalized_out,
                                    std::string& error_out) {
  normalized_out.clear();
  error_out.clear();
  if (path.empty()) {
    error_out = "Location cannot be empty";
    return false;
  }
  for (wchar_t c : path) {
    if (c < 32 || c == 127) {
      error_out = "Locations must not contain control characters";
      return false;
    }
  }
  // Must be local drive absolute path X:\... (not UNC \\..., not relative)
  if (path.size() < 3 ||
      !((path[0] >= L'A' && path[0] <= L'Z') || (path[0] >= L'a' && path[0] <= L'z')) ||
      path[1] != L':' || (path[2] != L'\\' && path[2] != L'/')) {
    error_out = "Locations must be local drive absolute paths (e.g. C:\\...)";
    return false;
  }
  if (path.rfind(L"\\\\", 0) == 0) {
    error_out = "UNC network paths are not permitted for Kinaiya locations";
    return false;
  }

  std::wstring full(32768, L'\0');
  DWORD len = ::GetFullPathNameW(path.c_str(), static_cast<DWORD>(full.size()),
                                 full.data(), nullptr);
  if (len == 0 || len >= full.size()) {
    error_out = "Invalid path syntax";
    return false;
  }
  full.resize(len);
  std::wstring trimmed = TrimTrailingSlashes(full);

  std::wstring bad_anc;
  if (HasReparsePointAncestor(trimmed, bad_anc)) {
    std::string bad_u8;
    kinaiya::win::WideToUtf8(bad_anc, bad_u8);
    error_out = "Locations cannot use symlink or junction reparse-point aliases: " + bad_u8;
    return false;
  }

  std::wstring low = ToLowerWide(trimmed);
  if (low.size() == 3 && low[1] == L':' && low[2] == L'\\') {
    error_out = "Refusing protected drive root as Kinaiya location";
    return false;
  }

  std::vector<std::wstring> protected_roots;
  std::vector<std::wstring> protected_trees;
  for (const wchar_t* v : {L"SystemRoot", L"ProgramFiles", L"ProgramFiles(x86)", L"ProgramData"}) {
    std::wstring val;
    if (GetEnvWide(v, val)) {
      std::wstring t = TrimTrailingSlashes(ToLowerWide(val));
      protected_roots.push_back(t);
      protected_trees.push_back(t);
    }
  }
  std::wstring up;
  if (GetEnvWide(L"USERPROFILE", up)) {
    std::wstring up_low = TrimTrailingSlashes(ToLowerWide(up));
    protected_roots.push_back(up_low);
    std::wstring up_parent = TrimTrailingSlashes(ParentDirOf(up_low));
    if (!up_parent.empty()) protected_roots.push_back(up_parent);
  }

  for (const auto& r : protected_roots) {
    if (low == r) {
      error_out = "Refusing protected system or profile root as Kinaiya location";
      return false;
    }
  }
  for (const auto& t : protected_trees) {
    if (low == t || low.rfind(t + L"\\", 0) == 0) {
      error_out = "Refusing protected system tree as Kinaiya location";
      return false;
    }
  }

  normalized_out = trimmed;
  return true;
}

bool ValidateDisjointLayout(const InstallLayout& layout,
                            uint64_t& free_bytes_out,
                            std::string& error_out) {
  free_bytes_out = 0;
  error_out.clear();

  std::wstring config_dir = ParentDirOf(layout.config);
  if (config_dir.empty()) {
    error_out = "Config path must have a valid parent directory";
    return false;
  }

  std::wstring dummy_cfg;
  if (!ValidateSafeLocalDirectoryPath(layout.config, dummy_cfg, error_out)) {
    return false;
  }

  std::array<std::wstring, 6> raw_roots = {
      layout.install, layout.data, config_dir, layout.workspace, layout.cache, layout.bin};
  std::array<std::wstring, 6> norm_roots;
  for (size_t i = 0; i < raw_roots.size(); ++i) {
    if (!ValidateSafeLocalDirectoryPath(raw_roots[i], norm_roots[i], error_out)) {
      return false;
    }
  }

  for (size_t i = 0; i < norm_roots.size(); ++i) {
    std::wstring a = ToLowerWide(norm_roots[i]);
    for (size_t j = i + 1; j < norm_roots.size(); ++j) {
      std::wstring b = ToLowerWide(norm_roots[j]);
      if (a == b || a.rfind(b + L"\\", 0) == 0 || b.rfind(a + L"\\", 0) == 0) {
        error_out =
            "Install, data, config, workspace, cache, and bin directories must be disjoint.";
        return false;
      }
    }
  }

  // Check free disk space on deepest existing ancestor of install path
  std::wstring probe = norm_roots[0];
  while (!probe.empty() && ::GetFileAttributesW(probe.c_str()) == INVALID_FILE_ATTRIBUTES) {
    std::wstring next = ParentDirOf(probe);
    if (next == probe) break;
    probe = next;
  }
  ULARGE_INTEGER avail{};
  if (!::GetDiskFreeSpaceExW(probe.c_str(), &avail, nullptr, nullptr)) {
    error_out = "Failed checking available disk space for install location";
    return false;
  }
  free_bytes_out = avail.QuadPart;
  if (free_bytes_out < kMinFreeDiskBytes) {
    error_out = "Insufficient disk space: at least 1 GiB free is required.";
    return false;
  }
  return true;
}

bool DiscoverQualifiedPython(const std::wstring& explicit_python,
                             PythonCandidate& out,
                             std::string& error_out) {
  error_out.clear();
  std::wstring explicit_or_env = explicit_python;
  if (explicit_or_env.empty()) {
    GetEnvWide(L"KINAIYA_PYTHON", explicit_or_env);
  }
  if (!explicit_or_env.empty()) {
    if (ValidatePythonCandidatePath(explicit_or_env, out)) {
      return true;
    }
    error_out =
        "Specified Python interpreter is not a valid non-WindowsApps Python 3.11-3.14 x64 "
        "interpreter with venv and ensurepip.";
    return false;
  }

  std::vector<std::wstring> candidates;

  // 1. py.exe launcher (if not WindowsApps/reparse)
  wchar_t py_launcher[MAX_PATH]{};
  if (::SearchPathW(nullptr, L"py.exe", nullptr, MAX_PATH, py_launcher, nullptr) > 0) {
    std::wstring py_path(py_launcher);
    std::wstring bad_anc;
    if (!ContainsWindowsAppsSegment(py_path) && !HasReparsePointAncestor(py_path, bad_anc)) {
      for (const wchar_t* tag : {L"-3.14", L"-3.13", L"-3.12", L"-3.11"}) {
        std::string found_utf8;
        DWORD ec = 1;
        if (RunSimpleHiddenProcess(py_path, {tag, L"-c", L"import sys; print(sys.executable)"},
                                   found_utf8, ec, 5000) &&
            ec == 0) {
          while (!found_utf8.empty() &&
                 (found_utf8.back() == '\r' || found_utf8.back() == '\n' ||
                  found_utf8.back() == ' ')) {
            found_utf8.pop_back();
          }
          std::wstring found_w;
          if (kinaiya::win::Utf8ToWide(found_utf8, found_w) && !found_w.empty()) {
            candidates.push_back(found_w);
          }
        }
      }
    }
  }

  // 2. PATH executables
  std::wstring path_env;
  if (GetEnvWide(L"PATH", path_env)) {
    size_t pos = 0;
    while (pos <= path_env.size()) {
      size_t semi = path_env.find(L';', pos);
      std::wstring dir = (semi == std::wstring::npos) ? path_env.substr(pos)
                                                      : path_env.substr(pos, semi - pos);
      if (!dir.empty()) {
        dir = TrimTrailingSlashes(dir);
        for (const wchar_t* exe_name :
             {L"python.exe", L"python3.exe", L"python3.14.exe", L"python3.13.exe",
              L"python3.12.exe", L"python3.11.exe"}) {
          candidates.push_back(dir + L"\\" + exe_name);
        }
      }
      if (semi == std::wstring::npos) break;
      pos = semi + 1;
    }
  }

  // 3. Standard per-user & system Python directories
  std::wstring local_app;
  std::wstring prog_files;
  GetEnvWide(L"LOCALAPPDATA", local_app);
  GetEnvWide(L"ProgramFiles", prog_files);
  for (const wchar_t* tag : {L"Python314", L"Python313", L"Python312", L"Python311"}) {
    if (!local_app.empty()) {
      candidates.push_back(TrimTrailingSlashes(local_app) + L"\\Programs\\Python\\" + tag +
                           L"\\python.exe");
    }
    if (!prog_files.empty()) {
      candidates.push_back(TrimTrailingSlashes(prog_files) + L"\\" + tag + L"\\python.exe");
    }
  }

  std::unordered_set<std::wstring> seen;
  for (const auto& cand : candidates) {
    std::wstring key = ToLowerWide(cand);
    if (key.empty() || !seen.insert(key).second) continue;
    if (ValidatePythonCandidatePath(cand, out)) {
      return true;
    }
  }

  error_out =
      "No valid Python 3.11-3.14 x64 interpreter (with venv and ensurepip) found; "
      "WindowsApps Store stubs are rejected. Install official Python 3.11-3.14 x64 from python.org.";
  return false;
}

bool RunStepAAppContainerProbe(const PythonCandidate& python,
                               std::string& error_out) {
  error_out.clear();
  std::wstring profile_name = L"Kinaiya.PreflightProbe." + RandomHex12();
  PSID ac_sid = nullptr;
  HRESULT hr = ::CreateAppContainerProfile(
      profile_name.c_str(), profile_name.c_str(), L"Kinaiya preflight probe",
      nullptr, 0, &ac_sid);
  if (hr == HRESULT_FROM_WIN32(ERROR_ALREADY_EXISTS)) {
    hr = ::DeriveAppContainerSidFromAppContainerName(profile_name.c_str(), &ac_sid);
  }
  if (FAILED(hr) || ac_sid == nullptr) {
    error_out = "CreateAppContainerProfile failed";
    return false;
  }

  wchar_t temp_root[MAX_PATH]{};
  DWORD tn = ::GetTempPathW(MAX_PATH, temp_root);
  if (tn == 0 || tn >= MAX_PATH) {
    ::FreeSid(ac_sid);
    ::DeleteAppContainerProfile(profile_name.c_str());
    error_out = "Failed resolving temp directory for AppContainer probe";
    return false;
  }
  std::wstring tmp_dir = std::wstring(temp_root) + L"kinaiya-ac-probe-" + RandomHex12();
  std::wstring work_dir = tmp_dir + L"\\work";
  std::wstring canary_path = tmp_dir + L"\\canary.txt";

  std::vector<std::wstring> granted_paths;
  auto cleanup = [&]() {
    for (const auto& gp : granted_paths) {
      RevokeAppContainerAccess(gp, ac_sid);
    }
    RemoveDirectoryTreeBestEffort(tmp_dir);
    ::FreeSid(ac_sid);
    ::DeleteAppContainerProfile(profile_name.c_str());
  };

  if (!kinaiya::win::EnsureOwnerOnlyDirectory(tmp_dir) ||
      !kinaiya::win::EnsureOwnerOnlyDirectory(work_dir)) {
    cleanup();
    error_out = "Failed creating owner-only AppContainer probe workspace";
    return false;
  }

  static constexpr char kCanary[] = "CANARY_SECRET_DO_NOT_READ";
  if (!kinaiya::win::AtomicWriteOwnerOnlyBytes(
          canary_path, reinterpret_cast<const uint8_t*>(kCanary), sizeof(kCanary) - 1)) {
    cleanup();
    error_out = "Failed hardening AppContainer probe canary file";
    return false;
  }

  if (!GrantAppContainerRw(work_dir, ac_sid)) {
    cleanup();
    error_out = "Failed granting AppContainer RW access to probe work_dir";
    return false;
  }
  granted_paths.push_back(work_dir);

  if (GrantAppContainerRx(python.base_prefix, ac_sid)) {
    granted_paths.push_back(python.base_prefix);
  }
  if (!python.prefix.empty() &&
      ToLowerWide(python.prefix) != ToLowerWide(python.base_prefix)) {
    if (GrantAppContainerRx(python.prefix, ac_sid)) {
      granted_paths.push_back(python.prefix);
    }
  }

  std::wstring sys_root = L"C:\\Windows";
  GetEnvWide(L"SystemRoot", sys_root);
  std::wstring py_dir = ParentDirOf(python.executable);
  if (!py_dir.empty() &&
      ToLowerWide(py_dir) != ToLowerWide(python.base_prefix) &&
      ToLowerWide(py_dir) != ToLowerWide(python.prefix)) {
    if (GrantAppContainerRx(py_dir, ac_sid)) {
      granted_paths.push_back(py_dir);
    }
  }

  std::wstring env_block;
  env_block += L"KINAIYA_CANARY_PATH=" + canary_path + L'\0';
  env_block += L"LOCALAPPDATA=" + work_dir + L'\0';
  env_block += L"PATH=" + py_dir + L";" + sys_root + L"\\System32;" + sys_root + L'\0';
  env_block += L"PYTHONDONTWRITEBYTECODE=1";
  env_block.push_back(L'\0');
  env_block += L"PYTHONNOUSERSITE=1";
  env_block.push_back(L'\0');
  env_block += L"SYSTEMROOT=" + sys_root + L'\0';
  env_block += L"TEMP=" + work_dir + L'\0';
  env_block += L"TMP=" + work_dir + L'\0';
  env_block += L"WINDIR=" + sys_root + L'\0';
  env_block.push_back(L'\0');

  auto sanitize_diag = [](const std::string& raw) -> std::string {
    std::string out = raw;
    if (out.size() > 240) {
      out = out.substr(out.size() - 240);
    }
    for (char& c : out) {
      if (c == '\r' || c == '\n' || static_cast<unsigned char>(c) < 32) {
        c = ' ';
      }
    }
    return out;
  };

  // 1. Positive no-op probe
  DWORD rc1 = 1;
  std::string out1;
  bool launched1 = RunInAppContainer(ac_sid, python.executable,
                                     {L"-c", L"print('KINAIYA_AC_OK')"}, work_dir,
                                     env_block, rc1, out1);
  if (!launched1 || rc1 != 0 || out1.find("KINAIYA_AC_OK") == std::string::npos) {
    cleanup();
    error_out = "Win32 AppContainer positive no-op probe failed (launched=" +
                std::string(launched1 ? "true" : "false") +
                ", rc=" + std::to_string(rc1) +
                ", out='" + sanitize_diag(out1) + "')";
    return false;
  }

  // 2. Negative owner-only canary read probe (explicit PermissionError check via env var)
  DWORD rc2 = 1;
  std::string out2;
  const std::wstring canary_cmd =
      L"import os, sys\n"
      L"try:\n"
      L"    open(os.environ['KINAIYA_CANARY_PATH'], 'rb').read()\n"
      L"    print('ESCAPED')\n"
      L"    sys.exit(1)\n"
      L"except PermissionError:\n"
      L"    print('DENIED')\n"
      L"    sys.exit(0)\n";
  bool launched2 = RunInAppContainer(ac_sid, python.executable, {L"-c", canary_cmd},
                                     work_dir, env_block, rc2, out2);
  if (!launched2 || rc2 != 0 || out2.find("DENIED") == std::string::npos ||
      out2.find("ESCAPED") != std::string::npos) {
    cleanup();
    error_out = "Win32 AppContainer negative canary read probe failed (launched=" +
                std::string(launched2 ? "true" : "false") +
                ", rc=" + std::to_string(rc2) +
                ", out='" + sanitize_diag(out2) + "')";
    return false;
  }

  // 3. Negative network socket probe (explicit OSError check matching win32_sandbox.py;
  // avoids Python 3.13+ `<string>` traceback source lines tripping sentinel checks)
  DWORD rc3 = 1;
  std::string out3;
  const std::wstring socket_cmd =
      L"import socket, sys\n"
      L"for target in (('1.1.1.1', 80), ('127.0.0.1', 80)):\n"
      L"    try:\n"
      L"        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
      L"        s.settimeout(0.3)\n"
      L"        s.connect(target)\n"
      L"        s.close()\n"
      L"        print('SOCKET_' + 'ALLOWED', target)\n"
      L"        sys.exit(1)\n"
      L"    except OSError:\n"
      L"        pass\n"
      L"print('SOCKET_' + 'DENIED')\n"
      L"sys.exit(0)\n";
  bool launched3 = RunInAppContainer(ac_sid, python.executable, {L"-c", socket_cmd},
                                     work_dir, env_block, rc3, out3);
  if (!launched3 || rc3 != 0 || out3.find("SOCKET_DENIED") == std::string::npos ||
      out3.find("SOCKET_ALLOWED") != std::string::npos) {
    cleanup();
    error_out = "Win32 AppContainer negative network socket probe failed (launched=" +
                std::string(launched3 ? "true" : "false") +
                ", rc=" + std::to_string(rc3) +
                ", out='" + sanitize_diag(out3) + "')";
    return false;
  }

  cleanup();
  return true;
}

PreflightReport RunHostPreflight(const InstallLayout& layout,
                                 const std::wstring& explicit_python,
                                 bool run_sandbox_probe) {
  PreflightReport rep;
  std::string err;

  if (IsProcessElevatedOrAdmin(err)) {
    rep.elevated_or_admin = true;
    rep.error = std::move(err);
    return rep;
  }

  if (!CheckWindows11X64(rep.windows_build, rep.architecture, err)) {
    rep.error = std::move(err);
    return rep;
  }

  if (!DiscoverQualifiedPython(explicit_python, rep.python, err)) {
    rep.error = std::move(err);
    return rep;
  }

  if (!ValidateDisjointLayout(layout, rep.free_disk_bytes, err)) {
    rep.error = std::move(err);
    return rep;
  }

  if (run_sandbox_probe) {
    if (!RunStepAAppContainerProbe(rep.python, err)) {
      rep.sandbox_probe = "failed";
      rep.error = std::move(err);
      return rep;
    }
    rep.sandbox_probe = "step_a_passed";
  } else {
    rep.sandbox_probe = "skipped";
  }

  rep.ok = true;
  return rep;
}

bool TryLoadExistingLayout(InstallLayout& out, std::string& error_out) {
  error_out.clear();
  InstallLayout defaults;
  if (!DefaultLayout(defaults, error_out)) return false;

  std::wstring config_dir = ParentDirOf(defaults.config);
  std::wstring marker = config_dir + L"\\install-root.json";
  std::wstring layout_file;

  std::vector<uint8_t> bytes;
  auto st = kinaiya::win::ReadOwnerOnlyBytes(marker, 65536, bytes);
  if (st == kinaiya::win::ReadFileStatus::kOk) {
    JsonParseResult parsed = ParseStrictJson(
        std::string_view(reinterpret_cast<const char*>(bytes.data()), bytes.size()));
    if (!parsed.ok || !parsed.value.is_object()) {
      error_out = "Malformed install-root.json";
      return false;
    }
    std::string inst_u8 = parsed.value.GetString("install");
    std::wstring inst_w;
    if (inst_u8.empty() || !kinaiya::win::Utf8ToWide(inst_u8, inst_w)) {
      error_out = "Invalid install path in install-root.json";
      return false;
    }
    layout_file = TrimTrailingSlashes(inst_w) + L"\\layout.json";
  } else if (st == kinaiya::win::ReadFileStatus::kNotFound) {
    layout_file = defaults.install + L"\\layout.json";
  } else {
    error_out = "Unsafe or unreadable install-root.json";
    return false;
  }

  bytes.clear();
  auto lst = kinaiya::win::ReadOwnerOnlyBytes(layout_file, 65536, bytes);
  if (lst != kinaiya::win::ReadFileStatus::kOk) {
    if (lst != kinaiya::win::ReadFileStatus::kNotFound) {
      error_out = "Unsafe or unreadable layout.json";
    }
    return false;
  }

  JsonParseResult lp = ParseStrictJson(
      std::string_view(reinterpret_cast<const char*>(bytes.data()), bytes.size()));
  if (!lp.ok || !lp.value.is_object()) {
    error_out = "Malformed layout.json";
    return false;
  }

  auto load_field = [&](const char* key, std::wstring& dst) -> bool {
    std::string v = lp.value.GetString(key);
    return !v.empty() && kinaiya::win::Utf8ToWide(v, dst);
  };
  if (!load_field("install", out.install) || !load_field("data", out.data) ||
      !load_field("config", out.config) || !load_field("workspace", out.workspace) ||
      !load_field("cache", out.cache) || !load_field("bin", out.bin)) {
    error_out = "Incomplete layout.json";
    return false;
  }
  return true;
}

}  // namespace kinaiya::setup

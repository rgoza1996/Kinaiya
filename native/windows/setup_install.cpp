#include "setup_install.h"

#include "kinaiya_win_security.h"
#include "setup_archive.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <bcrypt.h>
#include <knownfolders.h>
#include <objbase.h>
#include <shlobj.h>
#include <shobjidl.h>

#include <algorithm>
#include <array>
#include <cstring>
#include <thread>
#include <vector>

namespace kinaiya::setup {

namespace {

std::wstring TrimSlashes(std::wstring s) {
  while (s.size() > 3 && (s.back() == L'\\' || s.back() == L'/')) {
    s.pop_back();
  }
  return s;
}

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

std::wstring RandomHex16() {
  uint8_t bytes[8]{};
  ::BCryptGenRandom(nullptr, bytes, sizeof(bytes), BCRYPT_USE_SYSTEM_PREFERRED_RNG);
  static constexpr wchar_t kHex[] = L"0123456789abcdef";
  std::wstring out;
  for (uint8_t b : bytes) {
    out.push_back(kHex[(b >> 4) & 0xF]);
    out.push_back(kHex[b & 0xF]);
  }
  return out;
}

bool IsHex32Lower(std::string_view s) {
  if (s.size() != 32) return false;
  for (char c : s) {
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
  }
  return true;
}

bool IsDirNoReparse(const std::wstring& path) {
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0 &&
         (attrs & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
}

bool IsFileNoReparse(const std::wstring& path) {
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 &&
         (attrs & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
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

struct ScopedBootstrapCleanup {
  std::wstring dir;
  ~ScopedBootstrapCleanup() {
    if (!dir.empty()) {
      RemoveDirectoryTreeBestEffort(dir);
    }
  }
};

bool RunSubprocessWithPipes(const std::wstring& exe,
                            const std::vector<std::wstring>& args,
                            const std::wstring& cwd,
                            std::string* stdin_payload_mutable,
                            std::string& stdout_out,
                            std::string& stderr_out,
                            DWORD& exit_code_out,
                            DWORD timeout_ms) {
  stdout_out.clear();
  stderr_out.clear();
  exit_code_out = 1;

  SECURITY_ATTRIBUTES sa{};
  sa.nLength = sizeof(sa);
  sa.bInheritHandle = TRUE;

  HANDLE in_r = nullptr, in_w = nullptr;
  HANDLE out_r = nullptr, out_w = nullptr;
  HANDLE err_r = nullptr, err_w = nullptr;
  if (!::CreatePipe(&in_r, &in_w, &sa, 0)) return false;
  if (!::CreatePipe(&out_r, &out_w, &sa, 0)) {
    ::CloseHandle(in_r);
    ::CloseHandle(in_w);
    return false;
  }
  if (!::CreatePipe(&err_r, &err_w, &sa, 0)) {
    ::CloseHandle(in_r);
    ::CloseHandle(in_w);
    ::CloseHandle(out_r);
    ::CloseHandle(out_w);
    return false;
  }
  ::SetHandleInformation(in_w, HANDLE_FLAG_INHERIT, 0);
  ::SetHandleInformation(out_r, HANDLE_FLAG_INHERIT, 0);
  ::SetHandleInformation(err_r, HANDLE_FLAG_INHERIT, 0);

  std::wstring cmdline = QuoteArg(exe);
  for (const auto& a : args) {
    cmdline.push_back(L' ');
    cmdline += QuoteArg(a);
  }

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  si.dwFlags = STARTF_USESTDHANDLES;
  si.hStdInput = in_r;
  si.hStdOutput = out_w;
  si.hStdError = err_w;

  PROCESS_INFORMATION pi{};
  BOOL ok = ::CreateProcessW(
      exe.c_str(), cmdline.data(), nullptr, nullptr, TRUE,
      CREATE_NO_WINDOW, nullptr, cwd.empty() ? nullptr : cwd.c_str(),
      &si, &pi);

  ::CloseHandle(in_r);
  ::CloseHandle(out_w);
  ::CloseHandle(err_w);

  if (!ok) {
    ::CloseHandle(in_w);
    ::CloseHandle(out_r);
    ::CloseHandle(err_r);
    return false;
  }

  ::CloseHandle(pi.hThread);

  // Write stdin in full, then close write pipe and scrub buffer.
  if (stdin_payload_mutable != nullptr && !stdin_payload_mutable->empty()) {
    size_t off = 0;
    const size_t total = stdin_payload_mutable->size();
    while (off < total) {
      DWORD written = 0;
      DWORD chunk = static_cast<DWORD>(std::min<size_t>(total - off, 65536u));
      if (!::WriteFile(in_w, stdin_payload_mutable->data() + off, chunk, &written, nullptr) ||
          written == 0) {
        break;
      }
      off += written;
    }
    ::SecureZeroMemory(stdin_payload_mutable->data(), stdin_payload_mutable->size());
    stdin_payload_mutable->clear();
  }
  ::CloseHandle(in_w);

  std::thread err_thread([&]() {
    std::array<char, 4096> buf{};
    DWORD got = 0;
    while (stderr_out.size() < 262144 &&
           ::ReadFile(err_r, buf.data(), static_cast<DWORD>(buf.size()), &got, nullptr) &&
           got > 0) {
      stderr_out.append(buf.data(), got);
    }
    ::CloseHandle(err_r);
  });

  std::array<char, 4096> buf{};
  DWORD got = 0;
  while (stdout_out.size() < 4u * 1024u * 1024u &&
         ::ReadFile(out_r, buf.data(), static_cast<DWORD>(buf.size()), &got, nullptr) &&
         got > 0) {
    stdout_out.append(buf.data(), got);
  }
  ::CloseHandle(out_r);
  err_thread.join();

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

bool CreateShellShortcut(const std::wstring& lnk_path,
                         const std::wstring& target_exe,
                         const std::wstring& working_dir,
                         const std::wstring& description) {
  std::wstring dir = ParentDirOf(lnk_path);
  if (dir.empty()) return false;
  ::CreateDirectoryW(dir.c_str(), nullptr);

  IShellLinkW* link = nullptr;
  HRESULT hr = ::CoCreateInstance(CLSID_ShellLink, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_IShellLinkW, reinterpret_cast<void**>(&link));
  if (FAILED(hr) || link == nullptr) return false;

  link->SetPath(target_exe.c_str());
  link->SetWorkingDirectory(working_dir.c_str());
  link->SetDescription(description.c_str());
  link->SetIconLocation(target_exe.c_str(), 0);

  IPersistFile* pf = nullptr;
  hr = link->QueryInterface(IID_IPersistFile, reinterpret_cast<void**>(&pf));
  bool saved = false;
  if (SUCCEEDED(hr) && pf != nullptr) {
    hr = pf->Save(lnk_path.c_str(), TRUE);
    saved = SUCCEEDED(hr);
    pf->Release();
  }
  link->Release();
  return saved;
}

bool GetKnownFolderPathStr(REFKNOWNFOLDERID id, std::wstring& out) {
  out.clear();
  PWSTR ptr = nullptr;
  if (SUCCEEDED(::SHGetKnownFolderPath(id, 0, nullptr, &ptr)) && ptr != nullptr) {
    out = TrimSlashes(ptr);
    ::CoTaskMemFree(ptr);
    return !out.empty();
  }
  if (ptr != nullptr) ::CoTaskMemFree(ptr);
  return false;
}

bool ReadPlainFileSmall(const std::wstring& path,
                        size_t max_bytes,
                        std::string& out) {
  out.clear();
  HANDLE h = ::CreateFileW(
      path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
      FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) return false;
  FILE_ATTRIBUTE_TAG_INFO tag{};
  if (!::GetFileInformationByHandleEx(h, FileAttributeTagInfo, &tag, sizeof(tag)) ||
      (tag.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 ||
      (tag.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
    ::CloseHandle(h);
    return false;
  }
  LARGE_INTEGER sz{};
  if (!::GetFileSizeEx(h, &sz) || sz.QuadPart < 0 ||
      static_cast<uint64_t>(sz.QuadPart) > max_bytes) {
    ::CloseHandle(h);
    return false;
  }
  out.resize(static_cast<size_t>(sz.QuadPart));
  size_t off = 0;
  while (off < out.size()) {
    DWORD got = 0;
    if (!::ReadFile(h, out.data() + off,
                    static_cast<DWORD>(out.size() - off), &got, nullptr) ||
        got == 0) {
      ::CloseHandle(h);
      out.clear();
      return false;
    }
    off += got;
  }
  ::CloseHandle(h);
  return true;
}

}  // namespace

JsonValue LayoutToJson(const InstallLayout& layout) {
  auto w2u = [](const std::wstring& w) -> std::string {
    std::string u;
    kinaiya::win::WideToUtf8(w, u);
    return u;
  };
  JsonValue obj = JsonValue::MakeObject();
  obj.Set("install", JsonValue::String(w2u(layout.install)));
  obj.Set("data", JsonValue::String(w2u(layout.data)));
  obj.Set("config", JsonValue::String(w2u(layout.config)));
  obj.Set("workspace", JsonValue::String(w2u(layout.workspace)));
  obj.Set("cache", JsonValue::String(w2u(layout.cache)));
  obj.Set("bin", JsonValue::String(w2u(layout.bin)));
  return obj;
}

bool GetCurrentExePath(std::wstring& path_out) {
  path_out.clear();
  std::wstring buf(32768, L'\0');
  DWORD n = ::GetModuleFileNameW(nullptr, buf.data(), static_cast<DWORD>(buf.size()));
  if (n == 0 || n >= buf.size()) return false;
  buf.resize(n);
  if (!IsFileNoReparse(buf)) return false;
  path_out = std::move(buf);
  return true;
}

bool ResolveDesktopLauncherPath(const InstallLayout& layout,
                                const std::wstring& self_exe,
                                std::wstring& out) {
  out.clear();
  std::wstring self_dir = ParentDirOf(self_exe);
  if (!self_dir.empty()) {
    std::wstring sibling = self_dir + L"\\kinaiya-desktop.exe";
    if (IsFileNoReparse(sibling)) {
      out = sibling;
      return true;
    }
  }
  std::wstring bin_launcher = TrimSlashes(layout.bin) + L"\\kinaiya-desktop.exe";
  if (IsFileNoReparse(bin_launcher)) {
    out = bin_launcher;
    return true;
  }
  return false;
}

bool ResolveActiveSourceAndPython(const InstallLayout& layout,
                                  std::wstring& python_exe_out,
                                  std::wstring& source_root_out,
                                  std::string& error_out) {
  python_exe_out.clear();
  source_root_out.clear();
  error_out.clear();

  std::wstring inst = TrimSlashes(layout.install);
  std::vector<uint8_t> cur_bytes;
  if (kinaiya::win::ReadOwnerOnlyBytes(inst + L"\\current.json", 65536, cur_bytes) !=
      kinaiya::win::ReadFileStatus::kOk) {
    error_out = "Kinaiya is not currently installed (missing or unsafe current.json)";
    return false;
  }
  JsonParseResult cur_p = ParseStrictJson(
      std::string_view(reinterpret_cast<const char*>(cur_bytes.data()), cur_bytes.size()),
      65536);
  if (!cur_p.ok || !cur_p.value.is_object() ||
      cur_p.value.GetInt("schema_version", 0) != 1) {
    error_out = "Malformed current.json pointer";
    return false;
  }
  std::string gen_id = cur_p.value.GetString("generation");
  if (!IsHex32Lower(gen_id)) {
    error_out = "Invalid generation ID in current.json";
    return false;
  }
  std::wstring gen_w;
  kinaiya::win::Utf8ToWide(gen_id, gen_w);

  std::wstring gens_dir = inst + L"\\generations";
  std::wstring gen_dir = gens_dir + L"\\" + gen_w;
  if (!IsDirNoReparse(gens_dir) || !IsDirNoReparse(gen_dir)) {
    error_out = "Active generation directory is missing or unsafe";
    return false;
  }

  std::vector<uint8_t> rec_bytes;
  if (kinaiya::win::ReadOwnerOnlyBytes(gen_dir + L"\\receipt.json", 4u * 1024u * 1024u, rec_bytes) !=
      kinaiya::win::ReadFileStatus::kOk) {
    error_out = "Missing or unsafe generation receipt.json";
    return false;
  }
  JsonParseResult rec_p = ParseStrictJson(
      std::string_view(reinterpret_cast<const char*>(rec_bytes.data()), rec_bytes.size()),
      4u * 1024u * 1024u);
  if (!rec_p.ok || !rec_p.value.is_object()) {
    error_out = "Malformed generation receipt.json";
    return false;
  }
  std::string src_rel = rec_p.value.GetString("source");
  if (src_rel.empty() || src_rel.find("..") != std::string::npos ||
      src_rel.front() == '/' || src_rel.front() == '\\' ||
      src_rel.find(':') != std::string::npos) {
    error_out = "Invalid source path in generation receipt.json";
    return false;
  }
  std::replace(src_rel.begin(), src_rel.end(), '/', '\\');
  std::wstring src_rel_w;
  if (!kinaiya::win::Utf8ToWide(src_rel, src_rel_w)) {
    error_out = "Invalid UTF-8 source path in receipt.json";
    return false;
  }

  std::wstring py_exe = gen_dir + L"\\runtime\\Scripts\\python.exe";
  std::wstring src_dir = gen_dir + L"\\" + src_rel_w;
  if (!IsFileNoReparse(py_exe) || !IsDirNoReparse(src_dir) ||
      !IsFileNoReparse(src_dir + L"\\services\\distribution\\setup_bridge.py")) {
    error_out = "Active generation runtime or setup_bridge.py is missing or unsafe";
    return false;
  }

  python_exe_out = std::move(py_exe);
  source_root_out = std::move(src_dir);
  return true;
}

bool ResolveRecoverySourceAndPython(const InstallLayout& layout,
                                    const std::wstring& explicit_python,
                                    std::wstring& python_exe_out,
                                    std::wstring& source_root_out,
                                    std::string& error_out) {
  if (ResolveActiveSourceAndPython(layout, python_exe_out, source_root_out, error_out)) {
    return true;
  }
  // Fallback if interrupted during initial staging: check pending.json generation source
  std::wstring inst = TrimSlashes(layout.install);
  std::vector<uint8_t> pend_bytes;
  if (kinaiya::win::ReadOwnerOnlyBytes(inst + L"\\pending.json", 65536, pend_bytes) ==
      kinaiya::win::ReadFileStatus::kOk) {
    JsonParseResult pend = ParseStrictJson(
        std::string_view(reinterpret_cast<const char*>(pend_bytes.data()), pend_bytes.size()),
        65536);
    if (pend.ok && pend.value.is_object()) {
      std::string gen = pend.value.GetString("generation");
      if (IsHex32Lower(gen)) {
        std::wstring gen_w;
        kinaiya::win::Utf8ToWide(gen, gen_w);
        std::wstring src_cand = inst + L"\\generations\\" + gen_w + L"\\source";
        if (IsDirNoReparse(src_cand) &&
            IsFileNoReparse(src_cand + L"\\services\\distribution\\setup_bridge.py")) {
          PythonCandidate py;
          std::string py_err;
          if (DiscoverQualifiedPython(explicit_python, py, py_err)) {
            python_exe_out = py.executable;
            source_root_out = src_cand;
            error_out.clear();
            return true;
          }
        }
      }
    }
  }
  return false;
}

bool RunStepBSandboxProbe(const std::wstring& python_exe,
                          const std::wstring& source_root,
                          std::string& error_out) {
  error_out.clear();
  std::string out, err;
  DWORD ec = 1;
  if (!RunSubprocessWithPipes(
          python_exe,
          {L"-s", L"-E", L"-X", L"utf8", L"-m", L"core.platform.win32_sandbox",
           L"--preflight-probe"},
          source_root, nullptr, out, err, ec, 30000)) {
    error_out = "Failed executing Step B win32_sandbox preflight probe";
    return false;
  }
  if (ec != 0) {
    error_out = "Step B win32_sandbox preflight probe failed: " +
                (err.empty() ? out : err);
    return false;
  }
  JsonParseResult parsed = ParseStrictJson(out, 65536, 16);
  if (!parsed.ok || !parsed.value.is_object() || !parsed.value.GetBool("ok", false)) {
    error_out = "Step B win32_sandbox preflight probe reported failure";
    return false;
  }
  return true;
}

bool InvokeSetupBridge(const std::wstring& python_exe,
                       const std::wstring& source_root,
                       const std::string& action,
                       std::string& stdin_json_mutable,
                       JsonValue& response_out,
                       std::string& error_out,
                       uint32_t timeout_ms,
                       const std::wstring& cwd_override) {
  error_out.clear();
  if (stdin_json_mutable.size() > 256u * 1024u) {
    ::SecureZeroMemory(stdin_json_mutable.data(), stdin_json_mutable.size());
    stdin_json_mutable.clear();
    error_out = "Setup bridge payload exceeds 256 KiB bound";
    return false;
  }

  std::wstring bridge_py = TrimSlashes(source_root) + L"\\services\\distribution\\setup_bridge.py";
  if (!IsFileNoReparse(bridge_py)) {
    if (!stdin_json_mutable.empty()) {
      ::SecureZeroMemory(stdin_json_mutable.data(), stdin_json_mutable.size());
      stdin_json_mutable.clear();
    }
    error_out = "setup_bridge.py missing or unsafe";
    return false;
  }

  std::wstring action_w;
  if (!kinaiya::win::Utf8ToWide(action, action_w)) {
    error_out = "Invalid setup bridge action";
    return false;
  }

  std::wstring cwd = cwd_override.empty() ? source_root : cwd_override;
  std::string out, err;
  DWORD ec = 1;
  bool ran = RunSubprocessWithPipes(
      python_exe,
      {L"-I", L"-X", L"utf8", bridge_py, L"--action", action_w},
      cwd, &stdin_json_mutable, out, err, ec, timeout_ms);
  if (!ran) {
    error_out = "Failed launching Python setup_bridge (" + action + ")";
    return false;
  }

  while (!out.empty() && (out.back() == '\r' || out.back() == '\n')) {
    out.pop_back();
  }
  JsonParseResult parsed = ParseStrictJson(out, 4u * 1024u * 1024u, 64u);
  if (!parsed.ok || !parsed.value.is_object()) {
    error_out = "setup_bridge (" + action + ") returned invalid response" +
                (err.empty() ? "" : (": " + err));
    return false;
  }
  response_out = std::move(parsed.value);
  if (ec != 0 || !response_out.GetBool("ok", false)) {
    std::string msg = response_out.GetString("error");
    error_out = msg.empty() ? ("setup_bridge (" + action + ") failed") : msg;
    return false;
  }
  return true;
}

bool InstallOrUpdateFromRelease(const InstallLayout& layout,
                                const PythonCandidate& python,
                                const ResolvedRelease& release,
                                const std::wstring& self_exe,
                                bool shell_integration,
                                bool desktop_shortcut,
                                const StageProgressCallback& progress_cb,
                                JsonValue& stage_response_out,
                                std::string& error_out) {
  error_out.clear();
  if (!release.ok) {
    error_out = "Cannot install from an unresolved release";
    return false;
  }

  std::wstring cache_dir = TrimSlashes(layout.cache);
  if (!kinaiya::win::EnsureOwnerOnlyDirectory(cache_dir)) {
    error_out = "Failed creating owner-only cache directory";
    return false;
  }

  std::wstring bootstrap_dir = cache_dir + L"\\bootstrap-" + RandomHex16();
  if (!kinaiya::win::EnsureOwnerOnlyDirectory(bootstrap_dir)) {
    error_out = "Failed creating bootstrap staging directory";
    return false;
  }
  ScopedBootstrapCleanup cleanup{bootstrap_dir};

  std::wstring source_archive_path = release.source_artifact.local_path;
  if (source_archive_path.empty()) {
    source_archive_path = bootstrap_dir + L"\\source.tar.gz";
    if (progress_cb) {
      progress_cb({"download_source", 0, release.source_artifact.size,
                   "Downloading verified Python source archive..."});
    }
    auto dl_cb = [&](uint64_t d, uint64_t t) {
      if (progress_cb) {
        progress_cb({"download_source", d, t,
                     "Downloading verified Python source archive..."});
      }
    };
    if (!DownloadAndVerifyArtifact(release.source_artifact, source_archive_path,
                                   dl_cb, error_out)) {
      return false;
    }
  } else {
    if (!VerifyArtifactFile(source_archive_path, release.source_artifact, error_out)) {
      return false;
    }
  }

  std::wstring desktop_zip_path;
  if (release.desktop_artifact.has_value()) {
    desktop_zip_path = release.desktop_artifact->local_path;
    if (desktop_zip_path.empty()) {
      desktop_zip_path = bootstrap_dir + L"\\desktop.zip";
      if (progress_cb) {
        progress_cb({"download_desktop", 0, release.desktop_artifact->size,
                     "Downloading verified Windows desktop runtime..."});
      }
      auto dl_cb = [&](uint64_t d, uint64_t t) {
        if (progress_cb) {
          progress_cb({"download_desktop", d, t,
                       "Downloading verified Windows desktop runtime..."});
        }
      };
      if (!DownloadAndVerifyArtifact(*release.desktop_artifact, desktop_zip_path,
                                     dl_cb, error_out)) {
        return false;
      }
    } else {
      if (!VerifyArtifactFile(desktop_zip_path, *release.desktop_artifact, error_out)) {
        return false;
      }
    }
  }

  std::wstring setup_exe_path;
  if (release.setup_artifact.has_value()) {
    setup_exe_path = release.setup_artifact->local_path;
    if (setup_exe_path.empty()) {
      setup_exe_path = bootstrap_dir + L"\\kinaiya-setup.exe";
      if (progress_cb) {
        progress_cb({"download_setup", 0, release.setup_artifact->size,
                     "Downloading verified Windows setup executable..."});
      }
      auto dl_cb = [&](uint64_t d, uint64_t t) {
        if (progress_cb) {
          progress_cb({"download_setup", d, t,
                       "Downloading verified Windows setup executable..."});
        }
      };
      if (!DownloadAndVerifyArtifact(*release.setup_artifact, setup_exe_path,
                                     dl_cb, error_out)) {
        return false;
      }
    } else {
      if (!VerifyArtifactFile(setup_exe_path, *release.setup_artifact, error_out)) {
        return false;
      }
    }
  } else if (!self_exe.empty() && IsFileNoReparse(self_exe)) {
    setup_exe_path = self_exe;
  }

  if (progress_cb) {
    progress_cb({"extract_source", 0, 1,
                 "Extracting and verifying bootstrap source tree..."});
  }
  std::wstring unpacked_dir = bootstrap_dir + L"\\source";
  ArchiveExtractResult ext = ExtractVerifiedSourceTarGz(source_archive_path, unpacked_dir);
  if (!ext.ok) {
    error_out = ext.error;
    return false;
  }

  // Verify bundled release-identity.json matches manifest
  std::string id_raw;
  if (!ReadPlainFileSmall(ext.source_root + L"\\release-identity.json", 65536, id_raw)) {
    error_out = "Bootstrap source is missing release-identity.json";
    return false;
  }
  JsonParseResult id_p = ParseStrictJson(id_raw, 65536);
  if (!id_p.ok || !id_p.value.is_object() ||
      id_p.value.GetString("source_sha") != release.source_sha ||
      id_p.value.GetString("channel") != release.channel ||
      id_p.value.GetString("version") != release.version) {
    error_out = "Bundled source release-identity.json mismatch";
    return false;
  }

  // Step B: mandatory win32_sandbox preflight probe against unpacked source BEFORE commit
  if (progress_cb) {
    progress_cb({"step_b_probe", 0, 1,
                 "Running Step B Win32 AppContainer sandbox probe..."});
  }
  if (!RunStepBSandboxProbe(python.executable, ext.source_root, error_out)) {
    return false;
  }

  if (progress_cb) {
    progress_cb({"stage_runtime", 0, 1,
                 "Staging isolated Python virtual environment and desktop generation..."});
  }

  auto w2u = [](const std::wstring& w) -> std::string {
    std::string u;
    kinaiya::win::WideToUtf8(w, u);
    return u;
  };

  JsonValue req = JsonValue::MakeObject();
  req.Set("layout", LayoutToJson(layout));
  req.Set("release", release.manifest);
  req.Set("archive", JsonValue::String(w2u(source_archive_path)));
  if (!desktop_zip_path.empty()) {
    req.Set("desktop_zip", JsonValue::String(w2u(desktop_zip_path)));
  }
  if (!setup_exe_path.empty() && IsFileNoReparse(setup_exe_path)) {
    req.Set("setup_exe", JsonValue::String(w2u(setup_exe_path)));
  }
  std::wstring launcher_exe;
  if (ResolveDesktopLauncherPath(layout, self_exe, launcher_exe)) {
    req.Set("desktop_launcher_exe", JsonValue::String(w2u(launcher_exe)));
  }

  std::string req_json = req.Dump();
  if (!InvokeSetupBridge(python.executable, ext.source_root, "stage_runtime",
                         req_json, stage_response_out, error_out, 600000)) {
    return false;
  }

  if (shell_integration) {
    if (progress_cb) {
      progress_cb({"shell_integration", 0, 1,
                   "Creating per-user Start Menu shortcuts and Uninstall registration..."});
    }
    if (!RegisterShellIntegration(layout, release.version, desktop_shortcut, error_out)) {
      return false;
    }
  }

  return true;
}

bool RegisterShellIntegration(const InstallLayout& layout,
                              const std::string& display_version,
                              bool create_desktop_shortcut,
                              std::string& error_out) {
  error_out.clear();
  HRESULT co_hr = ::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
  bool did_coinit = SUCCEEDED(co_hr);

  std::wstring programs_dir;
  if (!GetKnownFolderPathStr(FOLDERID_Programs, programs_dir)) {
    if (did_coinit) ::CoUninitialize();
    error_out = "Failed resolving per-user Start Menu Programs folder";
    return false;
  }

  std::wstring bin_dir = TrimSlashes(layout.bin);
  std::wstring install_dir = TrimSlashes(layout.install);
  std::wstring desktop_launcher = bin_dir + L"\\kinaiya-desktop.exe";
  std::wstring setup_exe = install_dir + L"\\kinaiya-setup.exe";

  std::wstring app_target = IsFileNoReparse(desktop_launcher)
                                ? desktop_launcher
                                : (bin_dir + L"\\kinaiya.cmd");
  std::wstring app_workdir = IsFileNoReparse(desktop_launcher) ? bin_dir : layout.workspace;

  std::wstring start_app_lnk = programs_dir + L"\\Kinaiya.lnk";
  std::wstring start_maint_lnk = programs_dir + L"\\Kinaiya Setup & Maintenance.lnk";

  JsonValue shortcuts = JsonValue::MakeArray();
  auto w2u = [](const std::wstring& w) -> std::string {
    std::string u;
    kinaiya::win::WideToUtf8(w, u);
    return u;
  };

  if (CreateShellShortcut(start_app_lnk, app_target, app_workdir,
                          L"Kinaiya Personal AI Desktop")) {
    shortcuts.Push(JsonValue::String(w2u(start_app_lnk)));
  }
  if (IsFileNoReparse(setup_exe) &&
      CreateShellShortcut(start_maint_lnk, setup_exe, install_dir,
                          L"Kinaiya Setup, Configuration & Maintenance")) {
    shortcuts.Push(JsonValue::String(w2u(start_maint_lnk)));
  }

  if (create_desktop_shortcut) {
    std::wstring desktop_dir;
    if (GetKnownFolderPathStr(FOLDERID_Desktop, desktop_dir)) {
      std::wstring desk_lnk = desktop_dir + L"\\Kinaiya.lnk";
      if (CreateShellShortcut(desk_lnk, app_target, app_workdir,
                              L"Kinaiya Personal AI Desktop")) {
        shortcuts.Push(JsonValue::String(w2u(desk_lnk)));
      }
    }
  }

  if (did_coinit) ::CoUninitialize();

  // Per-user HKCU Uninstall registration (zero HKLM writes)
  static const wchar_t kUninstallKey[] =
      L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Kinaiya";
  HKEY hkey = nullptr;
  LONG reg_rc = ::RegCreateKeyExW(
      HKEY_CURRENT_USER, kUninstallKey, 0, nullptr, REG_OPTION_NON_VOLATILE,
      KEY_WRITE, nullptr, &hkey, nullptr);
  if (reg_rc == ERROR_SUCCESS && hkey != nullptr) {
    auto write_sz = [&](const wchar_t* name, const std::wstring& val) {
      ::RegSetValueExW(
          hkey, name, 0, REG_SZ,
          reinterpret_cast<const BYTE*>(val.c_str()),
          static_cast<DWORD>((val.size() + 1) * sizeof(wchar_t)));
    };
    auto write_dword = [&](const wchar_t* name, DWORD val) {
      ::RegSetValueExW(hkey, name, 0, REG_DWORD,
                       reinterpret_cast<const BYTE*>(&val), sizeof(val));
    };
    std::wstring ver_w;
    kinaiya::win::Utf8ToWide(display_version, ver_w);
    write_sz(L"DisplayName", L"Kinaiya");
    write_sz(L"DisplayVersion", ver_w.empty() ? L"1.0.0" : ver_w);
    write_sz(L"Publisher", L"Kinaiya");
    write_sz(L"InstallLocation", install_dir);
    write_sz(L"UninstallString", L"\"" + setup_exe + L"\" --uninstall-ui");
    write_sz(L"ModifyPath", L"\"" + setup_exe + L"\"");
    write_sz(L"DisplayIcon",
             IsFileNoReparse(desktop_launcher) ? desktop_launcher : setup_exe);
    write_dword(L"NoModify", 0);
    write_dword(L"NoRepair", 1);
    ::RegCloseKey(hkey);
  }

  JsonValue marker = JsonValue::MakeObject();
  marker.Set("schema_version", JsonValue::Int(1));
  marker.Set("shortcuts", std::move(shortcuts));
  marker.Set("uninstall_registry_key",
             JsonValue::String("HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Kinaiya"));
  std::string marker_str = marker.Dump(2) + "\n";
  if (!kinaiya::win::AtomicWriteOwnerOnlyBytes(
          install_dir + L"\\shell-integration.json",
          reinterpret_cast<const uint8_t*>(marker_str.data()),
          marker_str.size())) {
    error_out = "Failed writing shell-integration.json";
    return false;
  }
  return true;
}

void UnregisterShellIntegration(const InstallLayout& layout) {
  std::wstring marker_path = TrimSlashes(layout.install) + L"\\shell-integration.json";
  std::vector<uint8_t> bytes;
  if (kinaiya::win::ReadOwnerOnlyBytes(marker_path, 65536, bytes) !=
      kinaiya::win::ReadFileStatus::kOk) {
    return;
  }
  JsonParseResult parsed = ParseStrictJson(
      std::string_view(reinterpret_cast<const char*>(bytes.data()), bytes.size()),
      65536);
  if (parsed.ok && parsed.value.is_object()) {
    const JsonValue* arr = parsed.value.Find("shortcuts");
    if (arr != nullptr && arr->is_array()) {
      for (const auto& item : arr->as_array()) {
        if (!item.is_string()) continue;
        std::wstring lnk_w;
        if (kinaiya::win::Utf8ToWide(item.as_string(), lnk_w) &&
            IsFileNoReparse(lnk_w)) {
          ::DeleteFileW(lnk_w.c_str());
        }
      }
    }
    ::RegDeleteTreeW(HKEY_CURRENT_USER,
                     L"Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Kinaiya");
  }
  kinaiya::win::DeleteOwnerFile(marker_path);
}

bool IsExeInsideDirectory(const std::wstring& exe_path, const std::wstring& dir_path) {
  if (exe_path.empty() || dir_path.empty()) return false;
  std::wstring e = ToLowerWide(TrimSlashes(exe_path));
  std::wstring d = ToLowerWide(TrimSlashes(dir_path));
  return e == d || e.rfind(d + L"\\", 0) == 0;
}

bool LaunchTempMaintenanceSelf(const std::wstring& self_exe,
                               const std::vector<std::wstring>& args,
                               std::string& error_out) {
  error_out.clear();
  std::string exe_bytes;
  HANDLE in_h = ::CreateFileW(
      self_exe.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
      FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (in_h == INVALID_HANDLE_VALUE) {
    error_out = "Failed opening setup executable for maintenance temp copy";
    return false;
  }
  LARGE_INTEGER sz{};
  if (!::GetFileSizeEx(in_h, &sz) || sz.QuadPart <= 0 ||
      sz.QuadPart > 64LL * 1024LL * 1024LL) {
    ::CloseHandle(in_h);
    error_out = "Setup executable size out of bounds";
    return false;
  }
  exe_bytes.resize(static_cast<size_t>(sz.QuadPart));
  size_t off = 0;
  while (off < exe_bytes.size()) {
    DWORD got = 0;
    if (!::ReadFile(in_h, exe_bytes.data() + off,
                    static_cast<DWORD>(exe_bytes.size() - off), &got, nullptr) ||
        got == 0) {
      ::CloseHandle(in_h);
      error_out = "Failed reading setup executable bytes";
      return false;
    }
    off += got;
  }
  ::CloseHandle(in_h);

  wchar_t temp_root[MAX_PATH]{};
  DWORD tn = ::GetTempPathW(MAX_PATH, temp_root);
  if (tn == 0 || tn >= MAX_PATH) {
    error_out = "Failed resolving temp directory for maintenance executable";
    return false;
  }
  std::wstring root_str(temp_root);
  if (!root_str.empty() && root_str.back() != L'\\' && root_str.back() != L'/') {
    root_str.push_back(L'\\');
  }
  std::wstring temp_dir = root_str + L"kinaiya-maint-" + RandomHex16();
  if (!kinaiya::win::EnsureOwnerOnlyDirectory(temp_dir)) {
    error_out = "Failed creating owner-only temporary maintenance directory";
    return false;
  }
  std::wstring temp_exe = temp_dir + L"\\kinaiya-setup.exe";
  if (!kinaiya::win::AtomicWriteOwnerOnlyBytes(
          temp_exe, reinterpret_cast<const uint8_t*>(exe_bytes.data()),
          exe_bytes.size())) {
    RemoveDirectoryTreeBestEffort(temp_dir);
    error_out = "Failed writing owner-only temporary maintenance executable";
    return false;
  }

  std::wstring cmdline = QuoteArg(temp_exe);
  for (size_t i = 0; i < args.size(); ++i) {
    if (args[i] == L"--maintenance-temp") continue;
    if (args[i] == L"--parent-pid") {
      ++i;
      continue;
    }
    cmdline.push_back(L' ');
    cmdline += QuoteArg(args[i]);
  }
  cmdline += L" --maintenance-temp --parent-pid " + std::to_wstring(::GetCurrentProcessId());

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  PROCESS_INFORMATION pi{};
  if (!::CreateProcessW(temp_exe.c_str(), cmdline.data(), nullptr, nullptr,
                        FALSE, 0, nullptr, temp_dir.c_str(), &si, &pi)) {
    RemoveDirectoryTreeBestEffort(temp_dir);
    error_out = "Failed spawning temporary maintenance executable";
    return false;
  }
  ::CloseHandle(pi.hThread);
  ::CloseHandle(pi.hProcess);
  return true;
}

void ScheduleSelfDeleteOnExit(const std::wstring& target_exe_path,
                              bool remove_parent_dir) {
  if (target_exe_path.empty()) return;
  wchar_t sys_dir[MAX_PATH]{};
  DWORD n = ::GetSystemDirectoryW(sys_dir, MAX_PATH);
  if (n == 0 || n >= MAX_PATH) return;
  std::wstring cmd_exe = std::wstring(sys_dir) + L"\\cmd.exe";
  std::wstring cmdline = QuoteArg(cmd_exe) +
                         L" /d /c ping -n 2 127.0.0.1 >nul & del /f /q " +
                         QuoteArg(target_exe_path);
  if (remove_parent_dir) {
    std::wstring parent = ParentDirOf(target_exe_path);
    if (!parent.empty()) {
      cmdline += L" & rmdir /q " + QuoteArg(parent);
    }
  }
  STARTUPINFOW si{};
  si.cb = sizeof(si);
  PROCESS_INFORMATION pi{};
  if (::CreateProcessW(cmd_exe.c_str(), cmdline.data(), nullptr, nullptr,
                       FALSE, CREATE_NO_WINDOW, nullptr, nullptr, &si, &pi)) {
    ::CloseHandle(pi.hThread);
    ::CloseHandle(pi.hProcess);
  }
}

bool BridgeLoadDefaults(const InstallLayout& layout,
                        JsonValue& out,
                        std::string& error_out) {
  std::wstring py, src;
  if (!ResolveActiveSourceAndPython(layout, py, src, error_out)) return false;
  JsonValue req = JsonValue::MakeObject();
  req.Set("layout", LayoutToJson(layout));
  std::string payload = req.Dump();
  return InvokeSetupBridge(py, src, "load_defaults", payload, out, error_out, 30000);
}

bool BridgeDiscoverModels(const InstallLayout& layout,
                          JsonValue payload,
                          JsonValue& out,
                          std::string& error_out) {
  std::wstring py, src;
  if (!ResolveActiveSourceAndPython(layout, py, src, error_out)) return false;
  payload.Set("layout", LayoutToJson(layout));
  std::string s = payload.Dump();
  return InvokeSetupBridge(py, src, "discover_models", s, out, error_out, 20000);
}

bool BridgeCommitSetup(const InstallLayout& layout,
                       JsonValue payload,
                       JsonValue& out,
                       std::string& error_out) {
  std::wstring py, src;
  if (!ResolveActiveSourceAndPython(layout, py, src, error_out)) return false;
  payload.Set("layout", LayoutToJson(layout));
  std::string s = payload.Dump();
  return InvokeSetupBridge(py, src, "commit_setup", s, out, error_out, 30000);
}

bool BridgeProbeConnection(const InstallLayout& layout,
                           JsonValue payload,
                           JsonValue& out,
                           std::string& error_out) {
  std::wstring py, src;
  if (!ResolveActiveSourceAndPython(layout, py, src, error_out)) return false;
  payload.Set("layout", LayoutToJson(layout));
  std::string s = payload.Dump();
  return InvokeSetupBridge(py, src, "probe_connection", s, out, error_out, 20000);
}

bool BridgeIssuePairing(const InstallLayout& layout,
                        JsonValue& out,
                        std::string& error_out) {
  std::wstring py, src;
  if (!ResolveActiveSourceAndPython(layout, py, src, error_out)) return false;
  JsonValue req = JsonValue::MakeObject();
  req.Set("layout", LayoutToJson(layout));
  std::string s = req.Dump();
  return InvokeSetupBridge(py, src, "issue_pairing", s, out, error_out, 20000);
}

bool BridgeDoctor(const InstallLayout& layout,
                  bool probe_services,
                  JsonValue& out,
                  std::string& error_out) {
  std::wstring py, src;
  if (!ResolveActiveSourceAndPython(layout, py, src, error_out)) return false;
  JsonValue req = JsonValue::MakeObject();
  req.Set("layout", LayoutToJson(layout));
  req.Set("probe_services", JsonValue::Bool(probe_services));
  std::string s = req.Dump();
  return InvokeSetupBridge(py, src, "doctor", s, out, error_out, 30000);
}

namespace {

bool DiscoverHostPythonOutsideInstall(const InstallLayout& layout,
                                      const std::wstring& explicit_python,
                                      std::wstring& py_out,
                                      std::string& error_out) {
  PythonCandidate sys_py;
  std::wstring py_hint = explicit_python;
  if (!py_hint.empty() && IsExeInsideDirectory(py_hint, layout.install)) {
    py_hint.clear();
  }
  if (!DiscoverQualifiedPython(py_hint, sys_py, error_out)) {
    return false;
  }
  if (IsExeInsideDirectory(sys_py.executable, layout.install)) {
    error_out = "Qualified host Python must reside outside the install directory";
    return false;
  }
  py_out = sys_py.executable;
  return true;
}

}  // namespace

bool BridgeRecover(const InstallLayout& layout,
                   const std::wstring& explicit_python,
                   JsonValue& out,
                   std::string& error_out) {
  std::wstring unused_py, src;
  if (!ResolveRecoverySourceAndPython(layout, explicit_python, unused_py, src, error_out)) {
    return false;
  }
  std::wstring host_py;
  if (!DiscoverHostPythonOutsideInstall(layout, explicit_python, host_py, error_out)) {
    return false;
  }
  std::wstring safe_cwd = ParentDirOf(TrimSlashes(layout.install));
  if (safe_cwd.empty() || !IsDirNoReparse(safe_cwd)) safe_cwd.clear();
  JsonValue req = JsonValue::MakeObject();
  req.Set("layout", LayoutToJson(layout));
  std::string s = req.Dump();
  return InvokeSetupBridge(host_py, src, "recover", s, out, error_out, 60000, safe_cwd);
}

bool BridgeRollback(const InstallLayout& layout,
                    const std::wstring& explicit_python,
                    const std::string& generation_id,
                    JsonValue& out,
                    std::string& error_out) {
  std::wstring unused_py, src;
  if (!ResolveActiveSourceAndPython(layout, unused_py, src, error_out)) return false;
  std::wstring host_py;
  if (!DiscoverHostPythonOutsideInstall(layout, explicit_python, host_py, error_out)) {
    return false;
  }
  std::wstring safe_cwd = ParentDirOf(TrimSlashes(layout.install));
  if (safe_cwd.empty() || !IsDirNoReparse(safe_cwd)) safe_cwd.clear();
  JsonValue req = JsonValue::MakeObject();
  req.Set("layout", LayoutToJson(layout));
  req.Set("generation", JsonValue::String(generation_id));
  std::string s = req.Dump();
  return InvokeSetupBridge(host_py, src, "rollback", s, out, error_out, 60000, safe_cwd);
}

bool BridgeUninstall(const InstallLayout& layout,
                     const std::wstring& explicit_python,
                     bool delete_data,
                     const std::string& confirmation,
                     JsonValue& out,
                     std::string& error_out) {
  std::wstring unused_py, src;
  if (!ResolveRecoverySourceAndPython(layout, explicit_python, unused_py, src, error_out)) {
    return false;
  }
  std::wstring host_py;
  if (!DiscoverHostPythonOutsideInstall(layout, explicit_python, host_py, error_out)) {
    return false;
  }
  std::wstring safe_cwd = ParentDirOf(TrimSlashes(layout.install));
  if (safe_cwd.empty() || !IsDirNoReparse(safe_cwd)) {
    safe_cwd.clear();
  }
  JsonValue req = JsonValue::MakeObject();
  req.Set("layout", LayoutToJson(layout));
  req.Set("delete_data", JsonValue::Bool(delete_data));
  req.Set("confirmation", confirmation.empty() ? JsonValue::Null()
                                               : JsonValue::String(confirmation));
  std::string s = req.Dump();
  if (!InvokeSetupBridge(host_py, src, "uninstall", s, out, error_out,
                         120000, safe_cwd)) {
    return false;
  }
  UnregisterShellIntegration(layout);
  return true;
}

bool LaunchInstalledDesktop(const InstallLayout& layout,
                            bool from_setup,
                            std::string& error_out) {
  error_out.clear();
  std::wstring launcher = TrimSlashes(layout.bin) + L"\\kinaiya-desktop.exe";
  std::wstring target;
  std::wstring work_dir;

  if (IsFileNoReparse(launcher)) {
    target = launcher;
    work_dir = TrimSlashes(layout.bin);
  } else {
    // Try active generation desktop\kinaiya_flutter.exe directly
    std::wstring inst = TrimSlashes(layout.install);
    std::vector<uint8_t> cur_bytes;
    if (kinaiya::win::ReadOwnerOnlyBytes(inst + L"\\current.json", 65536, cur_bytes) ==
        kinaiya::win::ReadFileStatus::kOk) {
      JsonParseResult cur_p = ParseStrictJson(
          std::string_view(reinterpret_cast<const char*>(cur_bytes.data()),
                           cur_bytes.size()),
          65536);
      if (cur_p.ok && cur_p.value.is_object()) {
        std::string gen_id = cur_p.value.GetString("generation");
        if (IsHex32Lower(gen_id)) {
          std::wstring gen_w;
          kinaiya::win::Utf8ToWide(gen_id, gen_w);
          std::wstring ddir = inst + L"\\generations\\" + gen_w + L"\\desktop";
          std::wstring exe = ddir + L"\\kinaiya_flutter.exe";
          if (IsDirNoReparse(ddir) && IsFileNoReparse(exe)) {
            target = exe;
            work_dir = ddir;
          }
        }
      }
    }
  }

  if (target.empty()) {
    error_out = "Kinaiya Desktop executable is not staged in the active generation.";
    return false;
  }

  std::wstring cmdline = QuoteArg(target);
  if (from_setup) {
    cmdline += L" --from-setup";
  }

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  PROCESS_INFORMATION pi{};
  if (!::CreateProcessW(target.c_str(), cmdline.data(), nullptr, nullptr,
                        FALSE, 0, nullptr, work_dir.c_str(), &si, &pi)) {
    error_out = "Failed launching Kinaiya Desktop";
    return false;
  }
  ::CloseHandle(pi.hThread);
  ::CloseHandle(pi.hProcess);
  return true;
}

}  // namespace kinaiya::setup

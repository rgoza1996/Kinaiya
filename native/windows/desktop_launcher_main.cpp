#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <knownfolders.h>
#include <shlobj.h>

#include <string>
#include <vector>

#include "kinaiya_win_security.h"
#include "setup_json.h"

namespace {

std::wstring TrimSlashes(std::wstring s) {
  while (s.size() > 3 && (s.back() == L'\\' || s.back() == L'/')) {
    s.pop_back();
  }
  return s;
}

bool GetLocalAppData(std::wstring& out) {
  out.clear();
  DWORD needed = ::GetEnvironmentVariableW(L"LOCALAPPDATA", nullptr, 0);
  if (needed > 1) {
    out.resize(needed - 1);
    DWORD got = ::GetEnvironmentVariableW(L"LOCALAPPDATA", out.data(), needed);
    if (got > 0 && got < needed) {
      out = TrimSlashes(out);
      return true;
    }
    out.clear();
  }
  PWSTR known = nullptr;
  if (SUCCEEDED(::SHGetKnownFolderPath(FOLDERID_LocalAppData, 0, nullptr, &known)) &&
      known != nullptr) {
    out = TrimSlashes(known);
    ::CoTaskMemFree(known);
    return !out.empty();
  }
  if (known != nullptr) ::CoTaskMemFree(known);
  return false;
}

bool IsHex32Lower(std::string_view s) {
  if (s.size() != 32) return false;
  for (char c : s) {
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
  }
  return true;
}

bool IsReparsePointPath(const std::wstring& path) {
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
}

bool HasReparsePointAncestor(const std::wstring& full_path) {
  std::wstring cur = TrimSlashes(full_path);
  while (!cur.empty()) {
    if (IsReparsePointPath(cur)) return true;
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

bool IsSafeDirNoReparse(const std::wstring& path) {
  if (HasReparsePointAncestor(path)) return false;
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0 &&
         (attrs & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
}

bool IsSafeFileNoReparse(const std::wstring& path) {
  if (HasReparsePointAncestor(path)) return false;
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 &&
         (attrs & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
}

bool ReadAndParseOwnerJson(const std::wstring& path,
                           size_t max_bytes,
                           kinaiya::setup::JsonValue& out,
                           std::wstring& err_out) {
  std::vector<uint8_t> bytes;
  auto st = kinaiya::win::ReadOwnerOnlyBytes(path, max_bytes, bytes);
  if (st != kinaiya::win::ReadFileStatus::kOk) {
    err_out = L"Unable to verify or read Kinaiya installation metadata: " + path;
    return false;
  }
  auto parsed = kinaiya::setup::ParseStrictJson(
      std::string_view(reinterpret_cast<const char*>(bytes.data()), bytes.size()),
      max_bytes);
  if (!parsed.ok || !parsed.value.is_object()) {
    err_out = L"Malformed Kinaiya installation metadata: " + path;
    return false;
  }
  out = std::move(parsed.value);
  return true;
}

void ShowErrorBox(const std::wstring& msg) {
  ::MessageBoxW(nullptr, msg.c_str(), L"Kinaiya Desktop", MB_OK | MB_ICONERROR);
}

std::wstring RemainingCommandLine(PCWSTR full_cmd) {
  if (full_cmd == nullptr) return L"";
  const wchar_t* p = full_cmd;
  while (*p == L' ' || *p == L'\t') ++p;
  if (*p == L'"') {
    ++p;
    while (*p != L'\0' && *p != L'"') ++p;
    if (*p == L'"') ++p;
  } else {
    while (*p != L'\0' && *p != L' ' && *p != L'\t') ++p;
  }
  while (*p == L' ' || *p == L'\t') ++p;
  return std::wstring(p);
}

}  // namespace

int WINAPI WinMain(HINSTANCE, HINSTANCE, LPSTR, int nCmdShow) {
  std::wstring local_app;
  if (!GetLocalAppData(local_app)) {
    ShowErrorBox(L"Unable to locate %LOCALAPPDATA% for Kinaiya.");
    return 1;
  }

  std::wstring kinaiya_root = local_app + L"\\Kinaiya";
  std::wstring config_dir = kinaiya_root + L"\\config";
  if (HasReparsePointAncestor(config_dir)) {
    ShowErrorBox(L"Kinaiya configuration directory contains an unsafe reparse point.");
    return 1;
  }
  std::wstring install_root_marker = config_dir + L"\\install-root.json";
  std::wstring install_dir;

  std::vector<uint8_t> marker_bytes;
  auto marker_st = kinaiya::win::ReadOwnerOnlyBytes(install_root_marker, 65536, marker_bytes);
  if (marker_st == kinaiya::win::ReadFileStatus::kOk) {
    auto parsed = kinaiya::setup::ParseStrictJson(
        std::string_view(reinterpret_cast<const char*>(marker_bytes.data()),
                         marker_bytes.size()),
        65536);
    std::wstring w_inst;
    if (!parsed.ok || !parsed.value.is_object() ||
        !kinaiya::win::Utf8ToWide(parsed.value.GetString("install"), w_inst) ||
        w_inst.empty()) {
      ShowErrorBox(L"Kinaiya install-root.json is invalid. Run Kinaiya Setup & Maintenance.");
      return 1;
    }
    install_dir = TrimSlashes(w_inst);
  } else if (marker_st == kinaiya::win::ReadFileStatus::kNotFound) {
    install_dir = kinaiya_root + L"\\install";
  } else {
    ShowErrorBox(L"Kinaiya install-root.json failed owner-only security verification.");
    return 1;
  }

  if (!IsSafeDirNoReparse(install_dir)) {
    ShowErrorBox(L"Kinaiya installation directory is missing or unsafe. Run Kinaiya Setup.");
    return 1;
  }

  std::wstring err;
  kinaiya::setup::JsonValue layout_json;
  if (!ReadAndParseOwnerJson(install_dir + L"\\layout.json", 65536, layout_json, err)) {
    ShowErrorBox(err);
    return 1;
  }
  std::wstring layout_install;
  if (!kinaiya::win::Utf8ToWide(layout_json.GetString("install"), layout_install) ||
      _wcsicmp(TrimSlashes(layout_install).c_str(), install_dir.c_str()) != 0) {
    ShowErrorBox(L"Kinaiya layout.json does not match recorded install location.");
    return 1;
  }

  kinaiya::setup::JsonValue current_json;
  if (!ReadAndParseOwnerJson(install_dir + L"\\current.json", 65536, current_json, err)) {
    ShowErrorBox(err);
    return 1;
  }
  if (current_json.GetInt("schema_version", 0) != 1) {
    ShowErrorBox(L"Unsupported current.json schema version.");
    return 1;
  }
  std::string gen_id = current_json.GetString("generation");
  if (!IsHex32Lower(gen_id)) {
    ShowErrorBox(L"Invalid generation identifier in current.json.");
    return 1;
  }
  std::wstring gen_id_w;
  kinaiya::win::Utf8ToWide(gen_id, gen_id_w);

  std::wstring gens_dir = install_dir + L"\\generations";
  std::wstring gen_dir = gens_dir + L"\\" + gen_id_w;
  if (!IsSafeDirNoReparse(gens_dir) || !IsSafeDirNoReparse(gen_dir)) {
    ShowErrorBox(L"Active Kinaiya generation directory is missing or unsafe.");
    return 1;
  }

  kinaiya::setup::JsonValue receipt_json;
  if (!ReadAndParseOwnerJson(gen_dir + L"\\receipt.json",
                             4u * 1024u * 1024u, receipt_json, err)) {
    ShowErrorBox(err);
    return 1;
  }
  if (!receipt_json.Contains("release") || !receipt_json.Contains("source")) {
    ShowErrorBox(L"Kinaiya generation receipt.json is incomplete.");
    return 1;
  }

  std::wstring desktop_dir = gen_dir + L"\\desktop";
  std::wstring target_exe = desktop_dir + L"\\kinaiya_flutter.exe";
  if (!IsSafeDirNoReparse(desktop_dir) || !IsSafeFileNoReparse(target_exe)) {
    ShowErrorBox(L"Kinaiya Desktop client executable is missing or unsafe. Run Kinaiya Setup & Maintenance to repair.");
    return 1;
  }

  std::wstring extra_args = RemainingCommandLine(::GetCommandLineW());
  std::wstring cmdline = L"\"" + target_exe + L"\"";
  if (!extra_args.empty()) {
    cmdline.push_back(L' ');
    cmdline += extra_args;
  }

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  si.dwFlags = STARTF_USESHOWWINDOW;
  si.wShowWindow = static_cast<WORD>(nCmdShow);

  PROCESS_INFORMATION pi{};
  if (!::CreateProcessW(
          target_exe.c_str(), cmdline.data(), nullptr, nullptr, FALSE,
          0, nullptr, desktop_dir.c_str(), &si, &pi)) {
    ShowErrorBox(L"Failed launching Kinaiya Desktop client.");
    return 1;
  }
  ::CloseHandle(pi.hThread);
  ::CloseHandle(pi.hProcess);
  return 0;
}

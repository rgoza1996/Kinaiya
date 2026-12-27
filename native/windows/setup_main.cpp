#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <shellapi.h>

#include <cstdio>
#include <cstdlib>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

#include "kinaiya_win_security.h"
#include "setup_install.h"
#include "setup_json.h"
#include "setup_preflight.h"
#include "setup_release.h"
#include "setup_wizard_ui.h"

namespace {

using namespace kinaiya::setup;

std::string WToUtf8(std::wstring_view w) {
  std::string s;
  kinaiya::win::WideToUtf8(w, s);
  return s;
}

std::wstring Utf8ToW(std::string_view s) {
  std::wstring w;
  kinaiya::win::Utf8ToWide(s, w);
  return w;
}

std::wstring TrimSlashes(std::wstring s) {
  while (s.size() > 3 && (s.back() == L'\\' || s.back() == L'/')) {
    s.pop_back();
  }
  return s;
}

std::wstring ParentDirOf(const std::wstring& path) {
  size_t pos = path.find_last_of(L"\\/");
  if (pos == std::wstring::npos) return L"";
  if (pos == 2 && path.size() >= 3 && path[1] == L':') {
    return path.substr(0, 3);
  }
  return path.substr(0, pos);
}

void AttachParentConsoleIfUnredirected() {
  HANDLE hOut = ::GetStdHandle(STD_OUTPUT_HANDLE);
  HANDLE hErr = ::GetStdHandle(STD_ERROR_HANDLE);
  bool has_out = (hOut != nullptr && hOut != INVALID_HANDLE_VALUE &&
                  ::GetFileType(hOut) != FILE_TYPE_UNKNOWN);
  bool has_err = (hErr != nullptr && hErr != INVALID_HANDLE_VALUE &&
                  ::GetFileType(hErr) != FILE_TYPE_UNKNOWN);
  if (has_out && has_err) return;
  if (::AttachConsole(ATTACH_PARENT_PROCESS)) {
    FILE* f = nullptr;
    if (!has_out) freopen_s(&f, "CONOUT$", "w", stdout);
    if (!has_err) freopen_s(&f, "CONOUT$", "w", stderr);
    HANDLE hIn = ::GetStdHandle(STD_INPUT_HANDLE);
    if (hIn == nullptr || hIn == INVALID_HANDLE_VALUE ||
        ::GetFileType(hIn) == FILE_TYPE_UNKNOWN) {
      freopen_s(&f, "CONIN$", "r", stdin);
    }
  }
}

std::string ReadAllStdinBounded(size_t max_bytes, bool& ok_out) {
  ok_out = false;
  std::string out;
  HANDLE hIn = ::GetStdHandle(STD_INPUT_HANDLE);
  if (hIn == nullptr || hIn == INVALID_HANDLE_VALUE) return out;
  std::vector<char> buf(4096);
  DWORD got = 0;
  while (::ReadFile(hIn, buf.data(), static_cast<DWORD>(buf.size()), &got, nullptr) &&
         got > 0) {
    if (out.size() + got > max_bytes) {
      ::SecureZeroMemory(out.data(), out.size());
      out.clear();
      return out;
    }
    out.append(buf.data(), got);
  }
  ok_out = true;
  return out;
}

void EmitOutput(bool json_mode, const JsonValue& obj, const std::string& human_line) {
  if (json_mode) {
    std::cout << obj.Dump() << "\n";
  } else {
    std::cout << human_line << "\n";
  }
}

void EmitError(bool cli_mode, bool json_mode, const std::string& msg, const std::string& code = "error") {
  if (!cli_mode) {
    ::MessageBoxW(nullptr, Utf8ToW(msg).c_str(), L"Kinaiya Setup", MB_OK | MB_ICONERROR);
    return;
  }
  if (json_mode) {
    JsonValue err = JsonValue::MakeObject();
    err.Set("ok", JsonValue::Bool(false));
    err.Set("code", JsonValue::String(code));
    err.Set("error", JsonValue::String(msg));
    std::cout << err.Dump() << "\n";
  } else {
    std::cerr << "kinaiya-setup: " << msg << "\n";
  }
}

bool TryLoadLayoutFromInstallDir(const std::wstring& install_dir, InstallLayout& out) {
  std::vector<uint8_t> bytes;
  if (kinaiya::win::ReadOwnerOnlyBytes(TrimSlashes(install_dir) + L"\\layout.json",
                                       65536, bytes) !=
      kinaiya::win::ReadFileStatus::kOk) {
    return false;
  }
  JsonParseResult lp = ParseStrictJson(
      std::string_view(reinterpret_cast<const char*>(bytes.data()), bytes.size()),
      65536);
  if (!lp.ok || !lp.value.is_object()) return false;
  auto load = [&](const char* k, std::wstring& dst) {
    std::string v = lp.value.GetString(k);
    return !v.empty() && kinaiya::win::Utf8ToWide(v, dst);
  };
  return load("install", out.install) && load("data", out.data) &&
         load("config", out.config) && load("workspace", out.workspace) &&
         load("cache", out.cache) && load("bin", out.bin);
}

struct CliArgs {
  bool plan = false;
  bool check = false;
  bool yes = false;
  bool no_wizard = false;
  bool wizard = false;
  bool wizard_config_stdin = false;
  bool update = false;
  bool recover = false;
  bool doctor = false;
  bool uninstall = false;
  bool uninstall_ui = false;
  bool delete_data = false;
  bool no_shell_integration = false;
  bool desktop_shortcut = false;
  bool json = false;
  bool maintenance_temp = false;
  bool help = false;

  DWORD parent_pid = 0;
  std::string channel = "stable";
  std::string rollback_id;
  std::string reconfigure_section;
  std::string confirm_data_deletion;
  std::wstring bundle_dir;
  std::wstring install_dir;
  std::wstring data_dir;
  std::wstring config_path;
  std::wstring workspace_dir;
  std::wstring cache_dir;
  std::wstring bin_dir;
  std::wstring explicit_python;
  std::vector<std::wstring> raw_args;
};

bool ParseCliArgs(CliArgs& out, std::string& error_out) {
  int argc = 0;
  LPWSTR* argv = ::CommandLineToArgvW(::GetCommandLineW(), &argc);
  if (argv == nullptr) {
    error_out = "Failed parsing command line";
    return false;
  }

  auto need_val = [&](int& i, std::wstring& dst, const char* flag) -> bool {
    if (i + 1 >= argc) {
      error_out = std::string("Missing value for ") + flag;
      return false;
    }
    dst = argv[++i];
    return true;
  };

  for (int i = 1; i < argc; ++i) {
    std::wstring a = argv[i];
    out.raw_args.push_back(a);
    if (a == L"--plan") {
      out.plan = true;
    } else if (a == L"--check") {
      out.check = true;
    } else if (a == L"--yes") {
      out.yes = true;
    } else if (a == L"--no-wizard") {
      out.no_wizard = true;
    } else if (a == L"--wizard") {
      out.wizard = true;
    } else if (a == L"--wizard-config-stdin") {
      out.wizard_config_stdin = true;
    } else if (a == L"--update") {
      out.update = true;
    } else if (a == L"--recover") {
      out.recover = true;
    } else if (a == L"--doctor") {
      out.doctor = true;
    } else if (a == L"--uninstall") {
      out.uninstall = true;
    } else if (a == L"--uninstall-ui") {
      out.uninstall_ui = true;
    } else if (a == L"--delete-data") {
      out.delete_data = true;
    } else if (a == L"--no-shell-integration") {
      out.no_shell_integration = true;
    } else if (a == L"--desktop-shortcut") {
      out.desktop_shortcut = true;
    } else if (a == L"--json") {
      out.json = true;
    } else if (a == L"--maintenance-temp") {
      out.maintenance_temp = true;
    } else if (a == L"--help" || a == L"-h") {
      out.help = true;
    } else if (a == L"--channel") {
      std::wstring v;
      if (!need_val(i, v, "--channel")) {
        ::LocalFree(argv);
        return false;
      }
      out.channel = WToUtf8(v);
      if (out.channel != "stable" && out.channel != "nightly") {
        ::LocalFree(argv);
        error_out = "Channel must be 'stable' or 'nightly'";
        return false;
      }
    } else if (a == L"--bundle") {
      if (!need_val(i, out.bundle_dir, "--bundle")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--install-dir") {
      if (!need_val(i, out.install_dir, "--install-dir")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--data-dir") {
      if (!need_val(i, out.data_dir, "--data-dir")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--config") {
      if (!need_val(i, out.config_path, "--config")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--workspace") {
      if (!need_val(i, out.workspace_dir, "--workspace")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--cache-dir") {
      if (!need_val(i, out.cache_dir, "--cache-dir")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--bin-dir") {
      if (!need_val(i, out.bin_dir, "--bin-dir")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--python") {
      if (!need_val(i, out.explicit_python, "--python")) {
        ::LocalFree(argv);
        return false;
      }
    } else if (a == L"--rollback") {
      std::wstring v;
      if (!need_val(i, v, "--rollback")) {
        ::LocalFree(argv);
        return false;
      }
      out.rollback_id = WToUtf8(v);
    } else if (a == L"--reconfigure") {
      std::wstring v;
      if (!need_val(i, v, "--reconfigure")) {
        ::LocalFree(argv);
        return false;
      }
      out.reconfigure_section = WToUtf8(v);
    } else if (a == L"--confirm-data-deletion") {
      std::wstring v;
      if (!need_val(i, v, "--confirm-data-deletion")) {
        ::LocalFree(argv);
        return false;
      }
      out.confirm_data_deletion = WToUtf8(v);
    } else if (a == L"--parent-pid") {
      std::wstring v;
      if (!need_val(i, v, "--parent-pid")) {
        ::LocalFree(argv);
        return false;
      }
      out.parent_pid = static_cast<DWORD>(std::wcstoul(v.c_str(), nullptr, 10));
    } else {
      ::LocalFree(argv);
      error_out = "Unknown argument: " + WToUtf8(a);
      return false;
    }
  }
  ::LocalFree(argv);
  return true;
}

}  // namespace

int WINAPI WinMain(HINSTANCE hInstance, HINSTANCE, LPSTR, int) {
  CliArgs args;
  std::string parse_err;
  bool parse_ok = ParseCliArgs(args, parse_err);

  const bool cli_mode =
      args.plan || args.check || args.yes || args.no_wizard ||
      args.wizard_config_stdin || args.update || args.recover ||
      !args.rollback_id.empty() || args.doctor || args.uninstall ||
      args.json || args.help;

  if (cli_mode || !parse_ok) {
    AttachParentConsoleIfUnredirected();
  }

  if (!parse_ok) {
    EmitError(true, args.json, parse_err, "invalid_args");
    return 2;
  }

  if (args.help) {
    std::cout
        << "Kinaiya Windows 11 Native Setup & Maintenance\n"
        << "Usage: kinaiya-setup.exe [options]\n"
        << "  --plan | --check            Run preflight + release plan check\n"
        << "  --bundle <dir>              Use verified offline release bundle\n"
        << "  --channel stable|nightly    Select official release channel\n"
        << "  --install-dir <dir>         Override install directory\n"
        << "  --data-dir <dir>            Override private data directory\n"
        << "  --workspace <dir>           Override authorized workspace\n"
        << "  --python <exe>              Specify qualified Python 3.11-3.14 x64\n"
        << "  --yes [--no-wizard]         Headless install without GUI wizard\n"
        << "  --wizard                    Launch setup wizard GUI\n"
        << "  --wizard-config-stdin       Commit setup wizard JSON from stdin\n"
        << "  --update | --doctor | --recover | --rollback <id>\n"
        << "  --uninstall [--delete-data --confirm-data-deletion DELETE]\n"
        << "  --no-shell-integration      Skip Start Menu / Uninstall registration\n"
        << "  --json                      Emit machine-readable JSON output\n";
    return 0;
  }

  // Wait for parent setup process when running as temp maintenance copy
  if (args.maintenance_temp && args.parent_pid != 0) {
    HANDLE p = ::OpenProcess(SYNCHRONIZE, FALSE, args.parent_pid);
    if (p != nullptr) {
      ::WaitForSingleObject(p, 10000);
      ::CloseHandle(p);
    }
  }

  std::wstring self_exe;
  GetCurrentExePath(self_exe);
  struct SelfDeleteGuard {
    bool enabled = false;
    bool remove_parent = false;
    std::wstring path;
    ~SelfDeleteGuard() {
      if (enabled && !path.empty()) ScheduleSelfDeleteOnExit(path, remove_parent);
    }
  } self_del_guard{args.maintenance_temp, args.maintenance_temp, self_exe};

  // 1. Fail-closed elevation refusal BEFORE any state mutation or UI
  std::string elev_reason;
  if (IsProcessElevatedOrAdmin(elev_reason)) {
    EmitError(cli_mode, args.json, elev_reason, "elevation_refused");
    return 1;
  }

  // 2. Compute layout (honoring explicit overrides or existing recorded layout)
  InstallLayout layout;
  std::string layout_err;
  if (!DefaultLayout(layout, layout_err)) {
    EmitError(cli_mode, args.json, layout_err, "layout_error");
    return 1;
  }

  bool installed_mode = false;
  if (!args.install_dir.empty()) {
    InstallLayout loaded;
    if (TryLoadLayoutFromInstallDir(args.install_dir, loaded)) {
      layout = loaded;
      installed_mode = true;
    } else {
      std::wstring inst = TrimSlashes(args.install_dir);
      std::wstring base = ParentDirOf(inst);
      layout.install = inst;
      layout.data = args.data_dir.empty() ? (base + L"\\data") : TrimSlashes(args.data_dir);
      layout.config = args.config_path.empty() ? (base + L"\\config\\config.json")
                                               : TrimSlashes(args.config_path);
      layout.workspace = args.workspace_dir.empty() ? (base + L"\\workspace")
                                                    : TrimSlashes(args.workspace_dir);
      layout.cache = args.cache_dir.empty() ? (base + L"\\cache") : TrimSlashes(args.cache_dir);
      layout.bin = args.bin_dir.empty() ? (base + L"\\bin") : TrimSlashes(args.bin_dir);
    }
  } else {
    InstallLayout existing;
    std::string ex_err;
    if (TryLoadExistingLayout(existing, ex_err)) {
      layout = existing;
      installed_mode = true;
    } else if (!ex_err.empty() && !args.recover) {
      EmitError(cli_mode, args.json, ex_err, "layout_error");
      return 1;
    }
    if (!args.data_dir.empty()) layout.data = TrimSlashes(args.data_dir);
    if (!args.config_path.empty()) layout.config = TrimSlashes(args.config_path);
    if (!args.workspace_dir.empty()) layout.workspace = TrimSlashes(args.workspace_dir);
    if (!args.cache_dir.empty()) layout.cache = TrimSlashes(args.cache_dir);
    if (!args.bin_dir.empty()) layout.bin = TrimSlashes(args.bin_dir);
  }

  // Self-reexec from %LOCALAPPDATA%\Temp\kinaiya-maint-<rand>\ only for GUI uninstall
  // (CLI --uninstall runs synchronously in the parent process to preserve stdout/exit code).
  if (args.uninstall_ui && !cli_mode && !args.maintenance_temp &&
      !self_exe.empty() && IsExeInsideDirectory(self_exe, layout.install)) {
    std::string reexec_err;
    if (!LaunchTempMaintenanceSelf(self_exe, args.raw_args, reexec_err)) {
      EmitError(cli_mode, args.json, reexec_err, "uninstall_reexec_failed");
      return 1;
    }
    return 0;
  }

  // 3. Headless / scriptable CLI operations
  if (args.plan || args.check) {
    PreflightReport rep = RunHostPreflight(layout, args.explicit_python, true);
    if (!rep.ok) {
      EmitError(true, args.json, rep.error, "preflight_failed");
      return 1;
    }
    ResolvedRelease rel = args.bundle_dir.empty()
                              ? ResolveOfficialRelease(args.channel)
                              : ResolveOfflineBundle(args.bundle_dir, args.channel);
    if (!rel.ok) {
      EmitError(true, args.json, rel.error, "release_error");
      return 1;
    }
    JsonValue out = JsonValue::MakeObject();
    out.Set("ok", JsonValue::Bool(true));
    out.Set("platform", JsonValue::String("windows"));
    out.Set("windows_build", JsonValue::Int(static_cast<int64_t>(rep.windows_build)));
    out.Set("architecture", JsonValue::String(rep.architecture));
    out.Set("python", JsonValue::String(WToUtf8(rep.python.executable)));
    out.Set("python_version", JsonValue::String(rep.python.version));
    out.Set("channel", JsonValue::String(rel.channel));
    out.Set("version", JsonValue::String(rel.version));
    out.Set("source_sha", JsonValue::String(rel.source_sha));
    out.Set("download_bytes", JsonValue::Int(static_cast<int64_t>(rel.source_artifact.size)));
    out.Set("sandbox_probe", JsonValue::String(rep.sandbox_probe));
    out.Set("layout", LayoutToJson(layout));
    EmitOutput(args.json, out,
               "Preflight & release plan OK: " + rel.version + " (" +
                   rel.source_sha.substr(0, 12) + ")");
    return 0;
  }

  if (args.doctor) {
    JsonValue resp;
    std::string err;
    if (!BridgeDoctor(layout, true, resp, err)) {
      EmitError(true, args.json, err, "doctor_failed");
      return 1;
    }
    EmitOutput(args.json, resp, resp.Dump(2));
    return 0;
  }

  if (args.recover) {
    JsonValue resp;
    std::string err;
    if (!BridgeRecover(layout, args.explicit_python, resp, err)) {
      EmitError(true, args.json, err, "recover_failed");
      return 1;
    }
    EmitOutput(args.json, resp, resp.Dump(2));
    return 0;
  }

  if (!args.rollback_id.empty()) {
    JsonValue resp;
    std::string err;
    if (!BridgeRollback(layout, args.explicit_python, args.rollback_id, resp, err)) {
      EmitError(true, args.json, err, "rollback_failed");
      return 1;
    }
    EmitOutput(args.json, resp, resp.Dump(2));
    return 0;
  }

  if (args.uninstall) {
    JsonValue resp;
    std::string err;
    if (!BridgeUninstall(layout, args.explicit_python, args.delete_data,
                         args.confirm_data_deletion, resp, err)) {
      EmitError(true, args.json, err, "uninstall_failed");
      return 1;
    }
    if (!args.maintenance_temp && !self_exe.empty() &&
        IsExeInsideDirectory(self_exe, layout.install)) {
      // If installation.py renamed or left self_exe inside layout.install, schedule cleanup on exit.
      std::wstring current_path;
      if (GetCurrentExePath(current_path) &&
          IsExeInsideDirectory(current_path, layout.install)) {
        ScheduleSelfDeleteOnExit(current_path, false);
      } else {
        DWORD attrs = ::GetFileAttributesW(self_exe.c_str());
        if (attrs != INVALID_FILE_ATTRIBUTES) {
          ScheduleSelfDeleteOnExit(self_exe, false);
        }
      }
    }
    EmitOutput(args.json, resp, resp.Dump(2));
    return 0;
  }

  if (args.wizard_config_stdin) {
    bool stdin_ok = false;
    std::string raw_in = ReadAllStdinBounded(256u * 1024u, stdin_ok);
    if (!stdin_ok || raw_in.empty()) {
      EmitError(true, args.json, "Missing or oversized stdin wizard config", "invalid_input");
      return 1;
    }
    JsonParseResult parsed = ParseStrictJson(raw_in, 256u * 1024u, 32u);
    ::SecureZeroMemory(raw_in.data(), raw_in.size());
    raw_in.clear();
    if (!parsed.ok || !parsed.value.is_object()) {
      EmitError(true, args.json, "Malformed stdin wizard JSON: " + parsed.error,
                "invalid_input");
      return 1;
    }
    JsonValue resp;
    std::string err;
    if (!BridgeCommitSetup(layout, std::move(parsed.value), resp, err)) {
      EmitError(true, args.json, err, "commit_setup_failed");
      return 1;
    }
    EmitOutput(args.json, resp, resp.Dump(2));
    return 0;
  }

  if (args.yes || args.no_wizard || args.update) {
    PreflightReport rep = RunHostPreflight(layout, args.explicit_python, true);
    if (!rep.ok) {
      EmitError(true, args.json, rep.error, "preflight_failed");
      return 1;
    }
    ResolvedRelease rel = args.bundle_dir.empty()
                              ? ResolveOfficialRelease(args.channel)
                              : ResolveOfflineBundle(args.bundle_dir, args.channel);
    if (!rel.ok) {
      EmitError(true, args.json, rel.error, "release_error");
      return 1;
    }
    JsonValue stage_resp;
    std::string err;
    auto cb = [&](const StageProgressInfo& info) {
      if (!args.json && info.done == 0) {
        std::cout << info.message << "\n";
      }
    };
    if (!InstallOrUpdateFromRelease(layout, rep.python, rel, self_exe,
                                    !args.no_shell_integration,
                                    args.desktop_shortcut, cb, stage_resp, err)) {
      EmitError(true, args.json, err, "install_failed");
      return 1;
    }
    EmitOutput(args.json, stage_resp, stage_resp.Dump(2));
    return 0;
  }

  // 4. Interactive GUI Wizard / Maintenance Mode
  WizardLaunchOptions wopts;
  wopts.installed_mode = installed_mode;
  wopts.force_wizard = args.wizard;
  wopts.uninstall_ui = args.uninstall_ui;
  wopts.shell_integration = !args.no_shell_integration;
  wopts.desktop_shortcut = args.desktop_shortcut;
  wopts.channel = args.channel;
  wopts.reconfigure_section = args.reconfigure_section;
  wopts.bundle_dir = args.bundle_dir;
  wopts.explicit_python = args.explicit_python;
  wopts.self_exe = self_exe;
  wopts.layout = layout;
  return RunSetupWizardGui(hInstance, wopts);
}

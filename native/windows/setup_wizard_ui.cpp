#include "setup_wizard_ui.h"

#include "kinaiya_win_security.h"
#include "setup_install.h"
#include "setup_json.h"
#include "setup_release.h"

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <commctrl.h>
#include <dwmapi.h>
#include <objbase.h>
#include <objidl.h>
#include <shellapi.h>
#include <shlobj.h>
#include <shlwapi.h>
#include <shobjidl.h>
#include <uxtheme.h>
#include <gdiplus.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string>
#include <thread>
#include <vector>

namespace kinaiya::setup {

namespace {

constexpr UINT WM_APP_PREFLIGHT_DONE = WM_APP + 1;
constexpr UINT WM_APP_RELEASE_DONE = WM_APP + 2;
constexpr UINT WM_APP_STAGE_PROGRESS = WM_APP + 3;
constexpr UINT WM_APP_STAGE_DONE = WM_APP + 4;
constexpr UINT_PTR kAnimTimerId = 1;

// Kinaiya Moonlit Navy Design Tokens (apps/kinaiya_flutter/lib/ui/design_tokens.dart)
constexpr COLORREF kColBackground = RGB(6, 18, 32);     // #061220
constexpr COLORREF kColPanel = RGB(11, 27, 46);         // #0B1B2E
constexpr COLORREF kColRaised = RGB(16, 39, 66);        // #102742
constexpr COLORREF kColStroke = RGB(33, 60, 90);        // #213C5A
constexpr COLORREF kColText = RGB(243, 246, 255);       // #F3F6FF
constexpr COLORREF kColMuted = RGB(164, 185, 216);      // #A4B9D8
constexpr COLORREF kColIndigo = RGB(20, 16, 145);       // #141091
constexpr COLORREF kColBlue = RGB(7, 91, 255);          // #075BFF
constexpr COLORREF kColCyan = RGB(83, 174, 255);        // #53AEFF
constexpr COLORREF kColGreen = RGB(18, 213, 138);       // #12D58A
constexpr COLORREF kColErrorInk = RGB(255, 180, 171);   // #FFB4AB

// Embedded RCDATA resource IDs (native/windows/setup.rc)
constexpr int kResFontInterRegular = 201;
constexpr int kResFontInterSemiBold = 202;
constexpr int kResFontInterBold = 203;
constexpr int kResPngMoonlit = 204;
constexpr int kResPngSeatedIdle = 205;
constexpr int kResPngCore = 206;
constexpr int kResPngActivity = 207;
constexpr int kResPngGear = 209;
constexpr int kResPngMascot = 210;

// Frameless Window Geometry (96-DPI base px)
constexpr int kWinW = 1040;
constexpr int kWinH = 660;
constexpr int kTopBarH = 56;

// Stage 2 Floating Dark-Glass Card Geometry (right side; Kinaiya sprite visible on left)
constexpr int kS2Left = 348;
constexpr int kS2Top = 74;
constexpr int kS2Right = 1010;
constexpr int kS2Bottom = 634;
constexpr int kS2X = 374;
constexpr int kS2W = 610;

// Modal Geometry (Custom Installation / Settings)
constexpr int kModalLeft = 140;
constexpr int kModalTop = 74;
constexpr int kModalRight = 900;
constexpr int kModalBottom = 630;
constexpr int kModalX = 168;
constexpr int kModalW = 704;

enum CtrlId : int {
  // Top bar floating controls
  kIdTopGearBtn = 901,
  kIdTopMinBtn = 902,
  kIdTopCloseBtn = 903,

  // Navigation buttons
  kIdBack = 1001,
  kIdNext = 1002,
  kIdCancel = 1003,

  // Stage 1 Hero
  kIdHeroQuickBtn = 1011,
  kIdHeroCustomBtn = 1012,
  kIdHeroLocateBtn = 1013,
  kIdHeroChanStable = 1015,
  kIdHeroChanNightly = 1016,

  // Custom Installation Modal
  kIdChanStable = 1201,
  kIdChanNightly = 1202,
  kIdResolveBtn = 1203,
  kIdReleaseInfo = 1204,
  kIdEditInstall = 1205,
  kIdBrowseInstall = 1206,
  kIdEditData = 1207,
  kIdBrowseData = 1208,
  kIdEditWorkspace = 1209,
  kIdBrowseWorkspace = 1210,
  kIdChkDesktopShortcut = 1211,
  kIdCustomDiskLabel = 1212,
  kIdLocateExistingBtn = 1213,
  kIdCustomInstallGoBtn = 1214,
  kIdCustomCloseBtn = 1215,
  kIdRecBadge = 1216,
  kIdEditBundle = 1217,
  kIdBrowseBundle = 1218,
  kIdClearBundle = 1219,

  // Stage 1 Progress
  kIdStageBar = 1301,
  kIdStageStatus = 1302,
  kIdStageLog = 1303,
  kIdStageContinueBtn = 1304,
  kIdStageFinishBtn = 1305,
  kIdStagePctLabel = 1306,

  // Stage 2 Card 1: Preflight
  kIdPreflightText = 1101,
  kIdRecheckBtn = 1102,
  kIdPythonOrgBtn = 1103,
  kIdBrowsePythonBtn = 1104,

  // Stage 2 Card 2: Subsystems & Roles
  kIdTopoAll = 1401,
  kIdTopoAgent = 1402,
  kIdTopoConverse = 1403,
  kIdTopoReuseAgent = 1404,
  kIdTopoAdvancedToggle = 1405,
  kIdTopoAgentDecisions = 1406,
  kIdTopoDecisionsOnly = 1407,
  kIdTopoCoreOnly = 1408,

  // Stage 2 Card 3: Voice Pipeline Mode
  kIdVoiceCascade = 1451,
  kIdVoiceDuplex = 1452,
  kIdVoiceTextOnly = 1453,

  // Stage 2 Card 4: Providers, Models & Credentials
  kIdProvTabAgent = 1500,
  kIdProvTabConverse = 1520,
  kIdProvTabDecisions = 1521,
  kIdAgentPreset = 1501,
  kIdAgentAdapter = 1502,
  kIdAgentEndpoint = 1503,
  kIdAgentCloudConsent = 1504,
  kIdAgentCredMode = 1505,
  kIdAgentSecret = 1506,
  kIdAgentDiscoverBtn = 1507,
  kIdAgentModel = 1508,
  kIdAgentReasoning = 1509,
  kIdAgentHint = 1510,
  kIdConvAdapter = 1601,
  kIdConvEndpoint = 1602,
  kIdConvModel = 1603,
  kIdConvCloud = 1604,
  kIdConvSecret = 1605,
  kIdConvCredMode = 1611,
  kIdConvPreset = 1613,
  kIdConvDiscoverBtn = 1614,
  kIdDecAdapter = 1606,
  kIdDecEndpoint = 1607,
  kIdDecModel = 1608,
  kIdDecCloud = 1609,
  kIdDecSecret = 1610,
  kIdDecCredMode = 1612,
  kIdDecDiscoverBtn = 1615,

  // Stage 2 Card 5: Phone Companion Pairing & Finish
  kIdPairGenerateBtn = 1710,
  kIdPairCodeEdit = 1711,
  kIdPairCopyBtn = 1712,
  kIdPairSkipChk = 1713,
  kIdPairHostLabel = 1714,
  kIdReviewSummary = 1701,
  kIdProbeMetaBtn = 1703,
  kIdProbeInfBtn = 1704,
  kIdProbeStatus = 1705,
  kIdSaveAndLaunchBtn = 1706,

  // Settings / Maintenance Modal
  kIdSetTabInfo = 1820,
  kIdSetTabMaint = 1821,
  kIdSetCloseBtn = 1822,
  kIdMaintInfo = 1801,
  kIdMaintLaunchBtn = 1802,
  kIdMaintWizardBtn = 1803,
  kIdMaintUpdateBtn = 1804,
  kIdMaintDoctorBtn = 1805,
  kIdMaintRecoverBtn = 1806,
  kIdMaintRollbackEdit = 1807,
  kIdMaintRollbackBtn = 1808,
  kIdMaintUninstallBtn = 1809,
  kIdMaintOutput = 1810,
  kIdMaintLogBtn = 1811,

  // Uninstall Confirm
  kIdUninstDeleteDataChk = 1901,
  kIdUninstConfirmEdit = 1902,
  kIdUninstExecuteBtn = 1903,

  // Headers
  kIdPageHeader = 2001,
  kIdPageSubtitle = 2002,
};

enum class WizardPage {
  kHero,
  kCustomInstallModal,
  kStaging,
  kCardPreflight,
  kCardSubsystems,
  kCardVoicePipeline,
  kCardProviders,
  kCardPairingAndFinish,
  kSettingsModal,
  kUninstallConfirm,
};

std::wstring Utf8ToW(std::string_view s) {
  std::wstring w;
  kinaiya::win::Utf8ToWide(s, w);
  return w;
}

std::string WToUtf8(std::wstring_view w) {
  std::string s;
  kinaiya::win::WideToUtf8(w, s);
  return s;
}

std::wstring GetControlText(HWND ctrl) {
  if (ctrl == nullptr) return L"";
  int len = ::GetWindowTextLengthW(ctrl);
  if (len <= 0) return L"";
  std::wstring out(static_cast<size_t>(len) + 1, L'\0');
  int copied = ::GetWindowTextW(ctrl, out.data(), len + 1);
  out.resize(static_cast<size_t>(copied));
  return out;
}

std::wstring TrimWhitespaceW(const std::wstring& s) {
  size_t start = 0;
  while (start < s.size() && (s[start] == L' ' || s[start] == L'\t' ||
                              s[start] == L'\r' || s[start] == L'\n')) {
    ++start;
  }
  size_t end = s.size();
  while (end > start && (s[end - 1] == L' ' || s[end - 1] == L'\t' ||
                         s[end - 1] == L'\r' || s[end - 1] == L'\n')) {
    --end;
  }
  return s.substr(start, end - start);
}

void CopyTextToClipboard(HWND owner, const std::wstring& text) {
  if (text.empty()) return;
  if (!::OpenClipboard(owner)) return;
  ::EmptyClipboard();
  size_t bytes = (text.size() + 1) * sizeof(wchar_t);
  HGLOBAL hMem = ::GlobalAlloc(GMEM_MOVEABLE, bytes);
  if (hMem != nullptr) {
    void* ptr = ::GlobalLock(hMem);
    if (ptr != nullptr) {
      std::memcpy(ptr, text.c_str(), bytes);
      ::GlobalUnlock(hMem);
      ::SetClipboardData(CF_UNICODETEXT, hMem);
    } else {
      ::GlobalFree(hMem);
    }
  }
  ::CloseClipboard();
}

std::wstring FormatFreeDiskLabel(const std::wstring& path) {
  std::wstring probe = path;
  while (!probe.empty() && ::GetFileAttributesW(probe.c_str()) == INVALID_FILE_ATTRIBUTES) {
    size_t pos = probe.find_last_of(L"\\/");
    if (pos == std::wstring::npos) break;
    if (pos == 2 && probe.size() >= 3 && probe[1] == L':') {
      probe = probe.substr(0, 3);
      break;
    }
    probe = probe.substr(0, pos);
  }
  ULARGE_INTEGER avail{};
  if (probe.empty() || !::GetDiskFreeSpaceExW(probe.c_str(), &avail, nullptr, nullptr)) {
    return L"Available: unknown";
  }
  double gib = static_cast<double>(avail.QuadPart) / (1024.0 * 1024.0 * 1024.0);
  wchar_t buf[64]{};
  std::swprintf(buf, 64, L"Available: %.1f GiB", gib);
  return std::wstring(buf);
}

std::wstring BrowseForFolder(HWND owner, const wchar_t* title) {
  std::wstring result;
  HRESULT hr = ::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
  bool did_init = SUCCEEDED(hr);
  IFileOpenDialog* dlg = nullptr;
  if (SUCCEEDED(::CoCreateInstance(CLSID_FileOpenDialog, nullptr,
                                   CLSCTX_INPROC_SERVER,
                                   IID_PPV_ARGS(&dlg))) &&
      dlg != nullptr) {
    DWORD opts = 0;
    dlg->GetOptions(&opts);
    dlg->SetOptions(opts | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST);
    dlg->SetTitle(title);
    if (SUCCEEDED(dlg->Show(owner))) {
      IShellItem* item = nullptr;
      if (SUCCEEDED(dlg->GetResult(&item)) && item != nullptr) {
        PWSTR path = nullptr;
        if (SUCCEEDED(item->GetDisplayName(SIGDN_FILESYSPATH, &path)) && path != nullptr) {
          result = path;
          ::CoTaskMemFree(path);
        }
        item->Release();
      }
    }
    dlg->Release();
  }
  if (did_init) ::CoUninitialize();
  return result;
}

std::wstring BrowseForPythonExe(HWND owner) {
  std::wstring result;
  HRESULT hr = ::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
  bool did_init = SUCCEEDED(hr);
  IFileOpenDialog* dlg = nullptr;
  if (SUCCEEDED(::CoCreateInstance(CLSID_FileOpenDialog, nullptr,
                                   CLSCTX_INPROC_SERVER,
                                   IID_PPV_ARGS(&dlg))) &&
      dlg != nullptr) {
    COMDLG_FILTERSPEC spec[] = {{L"Python Executable (python.exe)", L"python.exe"}};
    dlg->SetFileTypes(1, spec);
    dlg->SetTitle(L"Select official Python 3.11-3.14 x64 python.exe");
    if (SUCCEEDED(dlg->Show(owner))) {
      IShellItem* item = nullptr;
      if (SUCCEEDED(dlg->GetResult(&item)) && item != nullptr) {
        PWSTR path = nullptr;
        if (SUCCEEDED(item->GetDisplayName(SIGDN_FILESYSPATH, &path)) && path != nullptr) {
          result = path;
          ::CoTaskMemFree(path);
        }
        item->Release();
      }
    }
    dlg->Release();
  }
  if (did_init) ::CoUninitialize();
  return result;
}

bool IsLocalEndpointStr(const std::string& ep) {
  std::string low;
  for (unsigned char c : ep) low.push_back(static_cast<char>(std::tolower(c)));
  return low.find("://127.0.0.1") != std::string::npos ||
         low.find("://localhost") != std::string::npos ||
         low.find("://[::1]") != std::string::npos;
}

Gdiplus::Bitmap* LoadPngResource(HINSTANCE hInst, int res_id) {
  HRSRC res = ::FindResourceW(hInst, MAKEINTRESOURCEW(res_id), RT_RCDATA);
  if (res == nullptr) return nullptr;
  DWORD sz = ::SizeofResource(hInst, res);
  HGLOBAL hg = ::LoadResource(hInst, res);
  if (hg == nullptr || sz == 0) return nullptr;
  const void* ptr = ::LockResource(hg);
  if (ptr == nullptr) return nullptr;
  IStream* stream = ::SHCreateMemStream(reinterpret_cast<const BYTE*>(ptr), sz);
  if (stream == nullptr) return nullptr;
  auto* bmp = Gdiplus::Bitmap::FromStream(stream);
  stream->Release();
  if (bmp != nullptr && bmp->GetLastStatus() != Gdiplus::Ok) {
    delete bmp;
    return nullptr;
  }
  return bmp;
}

void AddRoundedRectPath(Gdiplus::GraphicsPath& path,
                        const Gdiplus::RectF& r,
                        float radius) {
  float d = radius * 2.0f;
  if (d > r.Width) d = r.Width;
  if (d > r.Height) d = r.Height;
  path.Reset();
  path.AddArc(r.X, r.Y, d, d, 180.0f, 90.0f);
  path.AddArc(r.X + r.Width - d, r.Y, d, d, 270.0f, 90.0f);
  path.AddArc(r.X + r.Width - d, r.Y + r.Height - d, d, d, 0.0f, 90.0f);
  path.AddArc(r.X, r.Y + r.Height - d, d, d, 90.0f, 90.0f);
  path.CloseFigure();
}

Gdiplus::Color FromColorRef(COLORREF c, BYTE alpha = 255) {
  return Gdiplus::Color(alpha, GetRValue(c), GetGValue(c), GetBValue(c));
}

bool IsPrimaryButtonId(int id) {
  return id == kIdHeroQuickBtn || id == kIdCustomInstallGoBtn ||
         id == kIdStageContinueBtn || id == kIdNext ||
         id == kIdSaveAndLaunchBtn || id == kIdMaintLaunchBtn ||
         id == kIdPairGenerateBtn;
}

bool IsDangerButtonId(int id) {
  return id == kIdUninstExecuteBtn;
}

bool IsLinkButtonId(int id) {
  return id == kIdHeroCustomBtn || id == kIdHeroLocateBtn || id == kIdLocateExistingBtn;
}

bool IsTopChromeBtnId(int id) {
  return id == kIdTopGearBtn || id == kIdTopMinBtn || id == kIdTopCloseBtn;
}

bool IsHeroChannelBtnId(int id) {
  return id == kIdHeroChanStable || id == kIdHeroChanNightly;
}

std::string ReadTailTextFile(const std::wstring& path, size_t max_bytes) {
  HANDLE h = ::CreateFileW(
      path.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr,
      OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) {
    return "No install.log found yet.";
  }
  LARGE_INTEGER sz{};
  if (!::GetFileSizeEx(h, &sz) || sz.QuadPart <= 0) {
    ::CloseHandle(h);
    return "install.log is empty.";
  }
  if (static_cast<uint64_t>(sz.QuadPart) > max_bytes) {
    LARGE_INTEGER off{};
    off.QuadPart = sz.QuadPart - static_cast<LONGLONG>(max_bytes);
    ::SetFilePointerEx(h, off, nullptr, FILE_BEGIN);
  }
  std::string out(static_cast<size_t>(std::min<LONGLONG>(sz.QuadPart, max_bytes)), '\0');
  DWORD got = 0;
  if (!::ReadFile(h, out.data(), static_cast<DWORD>(out.size()), &got, nullptr)) {
    ::CloseHandle(h);
    return "Failed reading install.log.";
  }
  out.resize(got);
  ::CloseHandle(h);
  return out;
}

struct WizardState {
  HINSTANCE hInstance = nullptr;
  HWND hwnd = nullptr;
  UINT dpi = 96;

  // Embedded fonts & GDI+ assets
  std::vector<HANDLE> font_handles;
  ULONG_PTR gdiplus_token = 0;
  std::unique_ptr<Gdiplus::Bitmap> moonlit_bmp;
  std::array<std::unique_ptr<Gdiplus::Bitmap>, 4> seated_hero_frames;
  std::array<std::unique_ptr<Gdiplus::Bitmap>, 4> seated_s2_frames;
  std::array<std::unique_ptr<Gdiplus::Bitmap>, 4> activity_frames;
  std::array<std::unique_ptr<Gdiplus::Bitmap>, 16> core_frames;
  std::unique_ptr<Gdiplus::Bitmap> gear_bmp;
  std::unique_ptr<Gdiplus::Bitmap> mascot_bmp;

  HDC bg_dc = nullptr;
  HBITMAP bg_dib = nullptr;
  HGDIOBJ bg_old = nullptr;
  void* bg_bits = nullptr;
  HDC back_dc = nullptr;
  HBITMAP back_dib = nullptr;
  HGDIOBJ back_old = nullptr;
  void* back_bits = nullptr;
  int buf_w = 0;
  int buf_h = 0;

  HFONT title_font = nullptr;
  HFONT hero_font = nullptr;
  HFONT section_font = nullptr;
  HFONT ui_font = nullptr;
  HFONT small_font = nullptr;
  HFONT micro_font = nullptr;
  HFONT mono_font = nullptr;
  HFONT code_font = nullptr;

  HBRUSH br_bg = nullptr;
  HBRUSH br_panel = nullptr;
  HBRUSH br_raised = nullptr;

  // Animation state
  bool anim_enabled = true;
  ULONGLONG anim_start_ms = 0;
  ULONGLONG page_enter_ms = 0;

  WizardLaunchOptions opts;
  WizardPage page = WizardPage::kHero;
  WizardPage return_page = WizardPage::kHero;
  std::vector<HWND> page_ctrls;
  std::vector<int> muted_static_ids;

  HWND top_gear_btn = nullptr;
  HWND top_min_btn = nullptr;
  HWND top_close_btn = nullptr;
  HWND btn_back = nullptr;
  HWND btn_next = nullptr;
  HWND btn_cancel = nullptr;

  bool busy = false;
  bool quick_setup_flow = false;
  bool maint_update_flow = false;
  int stage_percent = 0;
  std::string stage_status_text = "Preparing installation...";
  std::string stage_log_text = "Starting Kinaiya installation pipeline...\r\n";
  PreflightReport preflight;
  ResolvedRelease release;
  bool staged_ok = false;

  // Card 2: Topology
  bool topo_agent = true;
  bool topo_converse = true;
  bool topo_decisions = true;
  bool reuse_agent_for_converse = true;
  bool show_advanced_topo = false;

  // Card 3: Voice Pipeline Mode ("cascade" | "duplex_experimental" | "text_only")
  std::string voice_pipeline = "cascade";

  // Card 4: Providers, Models & Credentials (tabbed: 0=Agent, 1=Converse, 2=Decisions)
  int prov_tab = 0;
  std::string agent_adapter = "lmstudio";
  std::string agent_endpoint = "http://127.0.0.1:1234/v1";
  std::string agent_model = "meta-llama/llama-3.2-3b-instruct";
  bool agent_allow_cloud = false;
  std::string agent_cred_mode = "none";  // none | save_env | env_ref | keep
  std::string agent_secret_or_env;
  std::string agent_reasoning = "none";
  std::vector<std::string> discovered_models;

  std::string conv_adapter = "lmstudio";
  std::string conv_endpoint = "http://127.0.0.1:1234/v1";
  std::string conv_model = "meta-llama/llama-3.2-3b-instruct";
  bool conv_allow_cloud = false;
  std::string conv_cred_mode = "none";
  std::string conv_secret;
  std::vector<std::string> conv_discovered_models;

  std::string dec_adapter = "compatible";
  std::string dec_endpoint = "http://127.0.0.1:1234/v1";
  std::string dec_model = "meta-llama/llama-3.2-3b-instruct";
  bool dec_allow_cloud = false;
  std::string dec_cred_mode = "none";
  std::string dec_secret;
  std::vector<std::string> dec_discovered_models;

  // Card 5: Phone Pairing & Finish
  std::string pairing_code;
  std::string pairing_session_url = "http://127.0.0.1:8760";
  bool pairing_skip = true;
  bool config_committed = false;
  std::string probe_status_text =
      "Not tested yet. Click Save & Launch Kinaiya to finish, or run a check above.";

  // Settings Modal (0=Host Info, 1=Maintenance & Repair)
  int settings_tab = 0;
  std::string maint_output_text;

  ~WizardState() {
    if (!agent_secret_or_env.empty()) {
      ::SecureZeroMemory(agent_secret_or_env.data(), agent_secret_or_env.size());
    }
    if (!conv_secret.empty()) {
      ::SecureZeroMemory(conv_secret.data(), conv_secret.size());
    }
    if (!dec_secret.empty()) {
      ::SecureZeroMemory(dec_secret.data(), dec_secret.size());
    }
    if (title_font != nullptr) ::DeleteObject(title_font);
    if (hero_font != nullptr) ::DeleteObject(hero_font);
    if (section_font != nullptr) ::DeleteObject(section_font);
    if (ui_font != nullptr) ::DeleteObject(ui_font);
    if (small_font != nullptr) ::DeleteObject(small_font);
    if (micro_font != nullptr) ::DeleteObject(micro_font);
    if (mono_font != nullptr) ::DeleteObject(mono_font);
    if (code_font != nullptr) ::DeleteObject(code_font);
    if (br_bg != nullptr) ::DeleteObject(br_bg);
    if (br_panel != nullptr) ::DeleteObject(br_panel);
    if (br_raised != nullptr) ::DeleteObject(br_raised);
    if (bg_dc != nullptr) {
      if (bg_old != nullptr) ::SelectObject(bg_dc, bg_old);
      if (bg_dib != nullptr) ::DeleteObject(bg_dib);
      ::DeleteDC(bg_dc);
    }
    if (back_dc != nullptr) {
      if (back_old != nullptr) ::SelectObject(back_dc, back_old);
      if (back_dib != nullptr) ::DeleteObject(back_dib);
      ::DeleteDC(back_dc);
    }
    moonlit_bmp.reset();
    for (auto& f : seated_hero_frames) f.reset();
    for (auto& f : seated_s2_frames) f.reset();
    for (auto& f : activity_frames) f.reset();
    for (auto& f : core_frames) f.reset();
    gear_bmp.reset();
    mascot_bmp.reset();
    if (gdiplus_token != 0) {
      Gdiplus::GdiplusShutdown(gdiplus_token);
      gdiplus_token = 0;
    }
    for (HANDLE fh : font_handles) {
      if (fh != nullptr) ::RemoveFontMemResourceEx(fh);
    }
  }

  int S(int px) const { return ::MulDiv(px, static_cast<int>(dpi), 96); }
};

std::unique_ptr<Gdiplus::Bitmap> PrescaleBitmapRect(
    Gdiplus::Bitmap* src, int sx, int sy, int sw, int sh, int dw, int dh) {
  if (src == nullptr || sw <= 0 || sh <= 0 || dw <= 0 || dh <= 0) return nullptr;
  auto dst = std::make_unique<Gdiplus::Bitmap>(dw, dh, PixelFormat32bppPARGB);
  if (dst->GetLastStatus() != Gdiplus::Ok) return nullptr;
  Gdiplus::Graphics g(dst.get());
  g.SetCompositingMode(Gdiplus::CompositingModeSourceOver);
  g.SetCompositingQuality(Gdiplus::CompositingQualityHighQuality);
  g.SetInterpolationMode(Gdiplus::InterpolationModeHighQualityBicubic);
  g.SetPixelOffsetMode(Gdiplus::PixelOffsetModeHighQuality);
  g.SetSmoothingMode(Gdiplus::SmoothingModeHighQuality);
  g.Clear(Gdiplus::Color(0, 0, 0, 0));
  g.DrawImage(src, Gdiplus::Rect(0, 0, dw, dh), sx, sy, sw, sh, Gdiplus::UnitPixel);
  return dst;
}

bool Create32bppDibDc(int w, int h, HDC& dc_out, HBITMAP& dib_out,
                      HGDIOBJ& old_out, void*& bits_out) {
  BITMAPINFO bmi{};
  bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
  bmi.bmiHeader.biWidth = w;
  bmi.bmiHeader.biHeight = -h;
  bmi.bmiHeader.biPlanes = 1;
  bmi.bmiHeader.biBitCount = 32;
  bmi.bmiHeader.biCompression = BI_RGB;
  HDC dc = ::CreateCompatibleDC(nullptr);
  if (dc == nullptr) return false;
  void* bits = nullptr;
  HBITMAP dib = ::CreateDIBSection(dc, &bmi, DIB_RGB_COLORS, &bits, nullptr, 0);
  if (dib == nullptr || bits == nullptr) {
    if (dib != nullptr) ::DeleteObject(dib);
    ::DeleteDC(dc);
    return false;
  }
  HGDIOBJ old = ::SelectObject(dc, dib);
  dc_out = dc;
  dib_out = dib;
  old_out = old;
  bits_out = bits;
  return true;
}

void DestroySurfaceBuffers(WizardState* st) {
  if (st->bg_dc != nullptr) {
    if (st->bg_old != nullptr) ::SelectObject(st->bg_dc, st->bg_old);
    if (st->bg_dib != nullptr) ::DeleteObject(st->bg_dib);
    ::DeleteDC(st->bg_dc);
    st->bg_dc = nullptr;
    st->bg_dib = nullptr;
    st->bg_old = nullptr;
    st->bg_bits = nullptr;
  }
  if (st->back_dc != nullptr) {
    if (st->back_old != nullptr) ::SelectObject(st->back_dc, st->back_old);
    if (st->back_dib != nullptr) ::DeleteObject(st->back_dib);
    ::DeleteDC(st->back_dc);
    st->back_dc = nullptr;
    st->back_dib = nullptr;
    st->back_old = nullptr;
    st->back_bits = nullptr;
  }
  st->buf_w = 0;
  st->buf_h = 0;
}

void EnsureStaticBackgroundCache(WizardState* st, int cw, int ch) {
  if (cw <= 0 || ch <= 0) return;
  if (st->bg_dc != nullptr && st->back_dc != nullptr &&
      st->buf_w == cw && st->buf_h == ch) {
    return;
  }
  DestroySurfaceBuffers(st);
  if (!Create32bppDibDc(cw, ch, st->bg_dc, st->bg_dib, st->bg_old, st->bg_bits) ||
      !Create32bppDibDc(cw, ch, st->back_dc, st->back_dib, st->back_old, st->back_bits)) {
    DestroySurfaceBuffers(st);
    return;
  }
  st->buf_w = cw;
  st->buf_h = ch;

  {
    Gdiplus::Graphics g(st->bg_dc);
    g.SetSmoothingMode(Gdiplus::SmoothingModeAntiAlias);
    g.SetInterpolationMode(Gdiplus::InterpolationModeHighQualityBicubic);
    g.SetPixelOffsetMode(Gdiplus::PixelOffsetModeHighQuality);

    Gdiplus::SolidBrush bg_br(FromColorRef(kColBackground));
    g.FillRectangle(&bg_br, 0, 0, cw, ch);
    if (st->moonlit_bmp) {
      float bw = static_cast<float>(st->moonlit_bmp->GetWidth());
      float bh = static_cast<float>(st->moonlit_bmp->GetHeight());
      float scale = std::max(static_cast<float>(cw) / bw, static_cast<float>(ch) / bh);
      float dw = bw * scale;
      float dh = bh * scale;
      Gdiplus::RectF dest((static_cast<float>(cw) - dw) * 0.5f,
                          (static_cast<float>(ch) - dh) * 0.5f, dw, dh);
      g.DrawImage(st->moonlit_bmp.get(), dest);
    }

    int scrim_y = static_cast<int>(ch * 0.52f);
    Gdiplus::LinearGradientBrush scrim(
        Gdiplus::Point(0, scrim_y), Gdiplus::Point(0, ch),
        Gdiplus::Color(0, 6, 18, 32), Gdiplus::Color(235, 6, 18, 32));
    g.FillRectangle(&scrim, 0, scrim_y, cw, ch - scrim_y);

    Gdiplus::LinearGradientBrush top_scrim(
        Gdiplus::Point(0, 0), Gdiplus::Point(0, st->S(kTopBarH + 14)),
        Gdiplus::Color(200, 6, 18, 32), Gdiplus::Color(0, 6, 18, 32));
    g.FillRectangle(&top_scrim, 0, 0, cw, st->S(kTopBarH + 14));

    if (st->mascot_bmp) {
      g.SetInterpolationMode(Gdiplus::InterpolationModeNearestNeighbor);
      g.DrawImage(st->mascot_bmp.get(), st->S(18), st->S(14));
    }
  }

  ::SetBkMode(st->bg_dc, TRANSPARENT);
  HGDIOBJ of = ::SelectObject(st->bg_dc, st->section_font);
  ::SetTextColor(st->bg_dc, kColText);
  RECT krc = {st->S(54), st->S(14), st->S(155), st->S(44)};
  ::DrawTextW(st->bg_dc, L"KINAIYA", -1, &krc, DT_LEFT | DT_VCENTER | DT_SINGLELINE);
  ::SelectObject(st->bg_dc, of);
  ::GdiFlush();
  st->moonlit_bmp.reset();
}

void LoadEmbeddedResources(WizardState* st) {
  Gdiplus::GdiplusStartupInput gsi;
  if (Gdiplus::GdiplusStartup(&st->gdiplus_token, &gsi, nullptr) == Gdiplus::Ok) {
    st->moonlit_bmp.reset(LoadPngResource(st->hInstance, kResPngMoonlit));

    if (std::unique_ptr<Gdiplus::Bitmap> mascot{LoadPngResource(st->hInstance, kResPngMascot)}) {
      st->mascot_bmp = PrescaleBitmapRect(
          mascot.get(), 0, 0, static_cast<int>(mascot->GetWidth()),
          static_cast<int>(mascot->GetHeight()), st->S(28), st->S(28));
    }
    if (std::unique_ptr<Gdiplus::Bitmap> gear{LoadPngResource(st->hInstance, kResPngGear)}) {
      st->gear_bmp = PrescaleBitmapRect(
          gear.get(), 0, 0, static_cast<int>(gear->GetWidth()),
          static_cast<int>(gear->GetHeight()), st->S(22), st->S(22));
    }
    if (std::unique_ptr<Gdiplus::Bitmap> seated{LoadPngResource(st->hInstance, kResPngSeatedIdle)}) {
      for (int idx : {0, 2}) {
        int col = idx % 2;
        int row = idx / 2;
        st->seated_hero_frames[idx] = PrescaleBitmapRect(
            seated.get(), col * 627, row * 576, 627, 576, st->S(356), st->S(326));
        st->seated_s2_frames[idx] = PrescaleBitmapRect(
            seated.get(), col * 627, row * 576, 627, 576, st->S(302), st->S(278));
      }
    }
    if (std::unique_ptr<Gdiplus::Bitmap> act{LoadPngResource(st->hInstance, kResPngActivity)}) {
      for (int idx = 0; idx < 4; ++idx) {
        int col = idx % 4;
        int row = idx / 4;
        st->activity_frames[idx] = PrescaleBitmapRect(
            act.get(), col * 313, row * 313, 313, 313, st->S(260), st->S(260));
      }
    }
    if (std::unique_ptr<Gdiplus::Bitmap> core{LoadPngResource(st->hInstance, kResPngCore)}) {
      for (int idx = 4; idx < 16; ++idx) {
        int col = idx % 4;
        int row = idx / 4;
        st->core_frames[idx] = PrescaleBitmapRect(
            core.get(), col * 313, row * 313, 313, 313, st->S(302), st->S(278));
      }
    }
  }

  for (int id : {kResFontInterRegular, kResFontInterSemiBold, kResFontInterBold}) {
    HRSRC res = ::FindResourceW(st->hInstance, MAKEINTRESOURCEW(id), RT_RCDATA);
    if (res == nullptr) continue;
    DWORD sz = ::SizeofResource(st->hInstance, res);
    HGLOBAL hg = ::LoadResource(st->hInstance, res);
    if (hg == nullptr || sz == 0) continue;
    void* ptr = ::LockResource(hg);
    if (ptr == nullptr) continue;
    DWORD count = 0;
    HANDLE fh = ::AddFontMemResourceEx(ptr, sz, nullptr, &count);
    if (fh != nullptr) {
      st->font_handles.push_back(fh);
    }
  }
}

void DestroyPageControls(WizardState* st) {
  for (HWND h : st->page_ctrls) {
    if (h != nullptr && ::IsWindow(h)) {
      ::DestroyWindow(h);
    }
  }
  st->page_ctrls.clear();
  st->muted_static_ids.clear();
}

HWND AddCtrl(WizardState* st,
             const wchar_t* cls,
             const wchar_t* text,
             DWORD style,
             DWORD ex_style,
             int x,
             int y,
             int w,
             int h,
             int id,
             HFONT font_override = nullptr,
             bool muted_label = false) {
  HWND ctrl = ::CreateWindowExW(
      ex_style, cls, text, WS_CHILD | WS_VISIBLE | style,
      st->S(x), st->S(y), st->S(w), st->S(h), st->hwnd,
      reinterpret_cast<HMENU>(static_cast<INT_PTR>(id)), st->hInstance, nullptr);
  if (ctrl != nullptr) {
    ::SendMessageW(ctrl, WM_SETFONT,
                   reinterpret_cast<WPARAM>(font_override ? font_override : st->ui_font),
                   TRUE);
    if (::wcscmp(cls, L"EDIT") == 0 || ::wcscmp(cls, L"COMBOBOX") == 0) {
      ::SetWindowTheme(ctrl, L"DarkMode_Explorer", nullptr);
    } else if (::wcscmp(cls, L"BUTTON") == 0 &&
               ((style & BS_AUTOCHECKBOX) != 0 || (style & BS_AUTORADIOBUTTON) != 0)) {
      ::SetWindowTheme(ctrl, L"", L"");
    }
    if (muted_label && id != 0) {
      st->muted_static_ids.push_back(id);
    }
    st->page_ctrls.push_back(ctrl);
  }
  return ctrl;
}

HWND AddOwnerBtn(WizardState* st,
                 const wchar_t* text,
                 int x,
                 int y,
                 int w,
                 int h,
                 int id) {
  return AddCtrl(st, L"BUTTON", text, BS_OWNERDRAW | WS_TABSTOP, 0,
                 x, y, w, h, id, st->ui_font);
}

void StartAsyncPreflight(WizardState* st) {
  if (st->busy) return;
  st->busy = true;
  InstallLayout layout = st->opts.layout;
  std::wstring py = st->opts.explicit_python;
  HWND hwnd = st->hwnd;
  std::thread([hwnd, layout, py]() {
    auto* rep = new PreflightReport(RunHostPreflight(layout, py, true));
    if (!::PostMessageW(hwnd, WM_APP_PREFLIGHT_DONE, 0, reinterpret_cast<LPARAM>(rep))) {
      delete rep;
    }
  }).detach();
}

void StartAsyncResolveRelease(WizardState* st) {
  if (st->busy) return;
  st->busy = true;
  std::string ch = st->opts.channel;
  std::wstring bundle = st->opts.bundle_dir;
  HWND hwnd = st->hwnd;
  std::thread([hwnd, ch, bundle]() {
    auto* rel = new ResolvedRelease(
        bundle.empty() ? ResolveOfficialRelease(ch)
                       : ResolveOfflineBundle(bundle, ch));
    if (!::PostMessageW(hwnd, WM_APP_RELEASE_DONE, 0, reinterpret_cast<LPARAM>(rel))) {
      delete rel;
    }
  }).detach();
}

void StartAsyncStaging(WizardState* st) {
  if (st->busy) return;
  st->busy = true;
  st->staged_ok = false;
  st->stage_percent = 8;
  st->stage_status_text = "Starting verification and isolated staging...";
  st->stage_log_text = "Starting Kinaiya installation pipeline...\r\n";

  HWND hwnd = st->hwnd;
  InstallLayout layout = st->opts.layout;
  PythonCandidate py = st->preflight.python;
  ResolvedRelease rel = st->release;
  std::wstring self_exe = st->opts.self_exe;
  bool shell_int = st->opts.shell_integration;
  bool desk_lnk = st->opts.desktop_shortcut;

  std::thread([hwnd, layout, py, rel, self_exe, shell_int, desk_lnk]() {
    JsonValue stage_resp;
    std::string err;
    auto cb = [hwnd](const StageProgressInfo& info) {
      auto* copy = new StageProgressInfo(info);
      if (!::PostMessageW(hwnd, WM_APP_STAGE_PROGRESS, 0, reinterpret_cast<LPARAM>(copy))) {
        delete copy;
      }
    };
    bool ok = InstallOrUpdateFromRelease(
        layout, py, rel, self_exe, shell_int, desk_lnk, cb, stage_resp, err);
    struct StageResultMsg {
      bool ok = false;
      std::string err;
    };
    auto* msg = new StageResultMsg{ok, err};
    if (!::PostMessageW(hwnd, WM_APP_STAGE_DONE, 0, reinterpret_cast<LPARAM>(msg))) {
      delete msg;
    }
  }).detach();
}

void BuildPage(WizardState* st, bool reset_fade = true);

void SwitchPage(WizardState* st, WizardPage target) {
  st->page = target;
  BuildPage(st, true);
}

void RefreshNavButtons(WizardState* st, bool invalidate = true) {
  bool show_s2_nav =
      (st->page == WizardPage::kCardPreflight || st->page == WizardPage::kCardSubsystems ||
       st->page == WizardPage::kCardVoicePipeline || st->page == WizardPage::kCardProviders ||
       st->page == WizardPage::kCardPairingAndFinish);

  ::ShowWindow(st->btn_back, show_s2_nav ? SW_SHOW : SW_HIDE);
  ::ShowWindow(st->btn_next,
               (show_s2_nav && st->page != WizardPage::kCardPairingAndFinish) ? SW_SHOW : SW_HIDE);
  ::ShowWindow(st->btn_cancel, show_s2_nav ? SW_SHOW : SW_HIDE);

  if (show_s2_nav) {
    ::EnableWindow(st->btn_back,
                   !st->busy && st->page != WizardPage::kCardPreflight &&
                       !(st->opts.installed_mode && st->page == WizardPage::kCardSubsystems));
    if (st->page == WizardPage::kCardPreflight) {
      ::EnableWindow(st->btn_next, !st->busy && st->preflight.ok);
    } else {
      ::EnableWindow(st->btn_next, !st->busy);
    }
    ::SetWindowTextW(st->btn_next, L"Continue >");
    ::SetWindowTextW(st->btn_cancel, L"Close");
  }
  if (invalidate) {
    ::InvalidateRect(st->hwnd, nullptr, FALSE);
  }
}

void SaveCurrentPageInputs(WizardState* st) {
  if (st->page == WizardPage::kCustomInstallModal) {
    HWND e_inst = ::GetDlgItem(st->hwnd, kIdEditInstall);
    HWND e_data = ::GetDlgItem(st->hwnd, kIdEditData);
    HWND e_ws = ::GetDlgItem(st->hwnd, kIdEditWorkspace);
    HWND e_bnd = ::GetDlgItem(st->hwnd, kIdEditBundle);
    HWND chk = ::GetDlgItem(st->hwnd, kIdChkDesktopShortcut);
    if (e_inst) st->opts.layout.install = GetControlText(e_inst);
    if (e_data) st->opts.layout.data = GetControlText(e_data);
    if (e_ws) st->opts.layout.workspace = GetControlText(e_ws);
    if (e_bnd) st->opts.bundle_dir = TrimWhitespaceW(GetControlText(e_bnd));
    if (chk) {
      st->opts.desktop_shortcut = (::SendMessageW(chk, BM_GETCHECK, 0, 0) == BST_CHECKED);
    }
  } else if (st->page == WizardPage::kCardSubsystems) {
    auto checked = [&](int id) {
      HWND h = ::GetDlgItem(st->hwnd, id);
      return h != nullptr && ::SendMessageW(h, BM_GETCHECK, 0, 0) == BST_CHECKED;
    };
    if (checked(kIdTopoAll)) {
      st->topo_agent = true;
      st->topo_converse = true;
      st->topo_decisions = true;
    } else if (checked(kIdTopoAgent)) {
      st->topo_agent = true;
      st->topo_converse = false;
      st->topo_decisions = false;
    } else if (checked(kIdTopoConverse)) {
      st->topo_agent = false;
      st->topo_converse = true;
      st->topo_decisions = true;
    } else if (checked(kIdTopoAgentDecisions)) {
      st->topo_agent = true;
      st->topo_converse = false;
      st->topo_decisions = true;
    } else if (checked(kIdTopoDecisionsOnly)) {
      st->topo_agent = false;
      st->topo_converse = false;
      st->topo_decisions = true;
    } else if (checked(kIdTopoCoreOnly)) {
      st->topo_agent = false;
      st->topo_converse = false;
      st->topo_decisions = false;
    }
    st->reuse_agent_for_converse = checked(kIdTopoReuseAgent);
    if (!st->topo_converse) {
      st->voice_pipeline = "text_only";
    } else if (st->voice_pipeline == "text_only") {
      st->voice_pipeline = "cascade";
    }
  } else if (st->page == WizardPage::kCardVoicePipeline) {
    auto checked = [&](int id) {
      HWND h = ::GetDlgItem(st->hwnd, id);
      return h != nullptr && ::SendMessageW(h, BM_GETCHECK, 0, 0) == BST_CHECKED;
    };
    if (checked(kIdVoiceDuplex)) {
      st->voice_pipeline = "duplex_experimental";
    } else if (checked(kIdVoiceTextOnly)) {
      st->voice_pipeline = "text_only";
    } else {
      st->voice_pipeline = "cascade";
    }
  } else if (st->page == WizardPage::kCardProviders) {
    if (st->prov_tab == 0) {
      st->agent_adapter = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdAgentAdapter)));
      st->agent_endpoint = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdAgentEndpoint)));
      st->agent_model = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdAgentModel)));
      st->agent_allow_cloud =
          (::SendMessageW(::GetDlgItem(st->hwnd, kIdAgentCloudConsent), BM_GETCHECK, 0, 0) ==
           BST_CHECKED);
      st->agent_cred_mode = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdAgentCredMode)));
      st->agent_secret_or_env = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdAgentSecret)));
      st->agent_reasoning = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdAgentReasoning)));
      if (st->reuse_agent_for_converse) {
        st->conv_adapter = st->agent_adapter;
        st->conv_endpoint = st->agent_endpoint;
        st->conv_model = st->agent_model;
        st->conv_allow_cloud = st->agent_allow_cloud;
        st->conv_cred_mode = st->agent_cred_mode;
        st->conv_secret = st->agent_secret_or_env;
      }
    } else if (st->prov_tab == 1) {
      st->conv_adapter = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdConvAdapter)));
      st->conv_endpoint = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdConvEndpoint)));
      st->conv_model = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdConvModel)));
      st->conv_allow_cloud =
          (::SendMessageW(::GetDlgItem(st->hwnd, kIdConvCloud), BM_GETCHECK, 0, 0) ==
           BST_CHECKED);
      st->conv_cred_mode = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdConvCredMode)));
      st->conv_secret = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdConvSecret)));
    } else if (st->prov_tab == 2) {
      st->dec_adapter = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdDecAdapter)));
      st->dec_endpoint = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdDecEndpoint)));
      st->dec_model = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdDecModel)));
      st->dec_allow_cloud =
          (::SendMessageW(::GetDlgItem(st->hwnd, kIdDecCloud), BM_GETCHECK, 0, 0) ==
           BST_CHECKED);
      st->dec_cred_mode = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdDecCredMode)));
      st->dec_secret = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdDecSecret)));
    }
  } else if (st->page == WizardPage::kCardPairingAndFinish) {
    HWND chk = ::GetDlgItem(st->hwnd, kIdPairSkipChk);
    if (chk) {
      st->pairing_skip = (::SendMessageW(chk, BM_GETCHECK, 0, 0) == BST_CHECKED);
    }
  }
}

JsonValue BuildCommitPayload(const WizardState* st) {
  JsonValue payload = JsonValue::MakeObject();
  if (!st->opts.reconfigure_section.empty()) {
    payload.Set("section", JsonValue::String(st->opts.reconfigure_section));
  }
  payload.Set("allow_existing", JsonValue::Bool(true));
  payload.Set("voice_pipeline", JsonValue::String(st->voice_pipeline));

  JsonValue topo = JsonValue::MakeObject();
  topo.Set("agent", JsonValue::Bool(st->topo_agent));
  topo.Set("converse", JsonValue::Bool(st->topo_converse));
  topo.Set("decisions", JsonValue::Bool(st->topo_decisions));
  payload.Set("topology", std::move(topo));

  auto add_role = [&](const char* key,
                      const std::string& profile_id,
                      const std::string& adapter,
                      const std::string& endpoint,
                      const std::string& model,
                      bool allow_cloud,
                      const std::string& cred_mode,
                      const std::string& secret_or_env,
                      const std::string& reasoning) {
    JsonValue role = JsonValue::MakeObject();
    role.Set("adapter", JsonValue::String(adapter));
    role.Set("endpoint", JsonValue::String(endpoint));
    role.Set("model", JsonValue::String(model));
    role.Set("allow_cloud", JsonValue::Bool(allow_cloud));
    role.Set("profile_id", JsonValue::String(profile_id));
    if (adapter == "lmstudio" || cred_mode == "none") {
      role.Set("credential_mode", JsonValue::String("none"));
    } else if (cred_mode == "keep") {
      role.Set("credential_mode", JsonValue::String("keep"));
    } else if (cred_mode == "env_ref") {
      if (secret_or_env.empty()) {
        role.Set("credential_mode", JsonValue::String("none"));
      } else {
        role.Set("credential_mode", JsonValue::String("env_ref"));
        role.Set("credential_env", JsonValue::String(secret_or_env));
      }
    } else if (secret_or_env.empty()) {
      role.Set("credential_mode", JsonValue::String("none"));
    } else {
      role.Set("credential_mode", JsonValue::String("save_env"));
      role.Set("api_key", JsonValue::String(secret_or_env));
    }
    if (!reasoning.empty() && adapter != "lmstudio") {
      role.Set("reasoning_effort", JsonValue::String(reasoning));
    }
    payload.Set(key, std::move(role));
  };

  if (st->topo_agent) {
    add_role("agent", "p01", st->agent_adapter, st->agent_endpoint, st->agent_model,
             st->agent_allow_cloud, st->agent_cred_mode, st->agent_secret_or_env,
             st->agent_reasoning);
  }
  if (st->topo_converse) {
    add_role("converse", "p02", st->conv_adapter, st->conv_endpoint, st->conv_model,
             st->conv_allow_cloud, st->conv_cred_mode, st->conv_secret, "");
  }
  if (st->topo_decisions) {
    add_role("decisions", "p03", st->dec_adapter, st->dec_endpoint, st->dec_model,
             st->dec_allow_cloud, st->dec_cred_mode, st->dec_secret, "");
  }
  return payload;
}

void LoadDefaultsIntoState(WizardState* st) {
  JsonValue ld;
  std::string ld_err;
  if (!BridgeLoadDefaults(st->opts.layout, ld, ld_err)) return;

  const JsonValue* topo = ld.Find("effective_topology");
  if (topo != nullptr && topo->is_object()) {
    st->topo_agent = topo->GetBool("agent", true);
    st->topo_converse = topo->GetBool("converse", false);
    st->topo_decisions = topo->GetBool("decisions", false);
  }
  std::string vp = ld.GetString("voice_pipeline");
  if (vp == "cascade" || vp == "duplex_experimental" || vp == "text_only") {
    st->voice_pipeline = vp;
  }

  auto profile_has_key = [&](const std::string& pid) -> bool {
    const JsonValue* profs = ld.Find("profiles");
    if (profs == nullptr || !profs->is_array()) return false;
    for (const auto& p : profs->as_array()) {
      if (p.is_object() && p.GetString("profile_id") == pid) {
        return p.GetBool("has_api_key", false);
      }
    }
    return false;
  };

  const JsonValue* defs = ld.Find("defaults");
  if (defs == nullptr || !defs->is_object()) return;

  std::string ep = defs->GetString("endpoint");
  std::string mod = defs->GetString("model");
  bool ac = (defs->GetString("allow_cloud") == "yes");
  std::string cred_env = defs->GetString("credential_env");

  if (!ep.empty()) {
    size_t eq = ep.find('=');
    if (eq != std::string::npos && ep.find("://") > eq) {
      st->agent_adapter = ep.substr(0, eq);
      st->agent_endpoint = ep.substr(eq + 1);
    } else {
      st->agent_endpoint = ep;
      st->agent_adapter = (ac || !cred_env.empty()) ? "meta" : "lmstudio";
    }
  }
  if (!mod.empty()) st->agent_model = mod;
  st->agent_allow_cloud = ac;
  if (st->agent_adapter != "lmstudio" && !cred_env.empty()) {
    if (cred_env == "KINAIYA_PROVIDER_P01_API_KEY" && profile_has_key("p01")) {
      st->agent_cred_mode = "keep";
      st->agent_secret_or_env.clear();
    } else {
      st->agent_cred_mode = "env_ref";
      st->agent_secret_or_env = cred_env;
    }
  }

  std::string ca = defs->GetString("converse_adapter");
  std::string cep = defs->GetString("converse_endpoint");
  std::string cmod = defs->GetString("converse_model");
  bool cac = (defs->GetString("converse_allow_cloud") == "yes");
  std::string ccred = defs->GetString("converse_credential_env");
  if (!ca.empty()) st->conv_adapter = ca;
  if (!cep.empty()) st->conv_endpoint = cep;
  if (!cmod.empty()) st->conv_model = cmod;
  st->conv_allow_cloud = cac;
  if (st->conv_adapter != "lmstudio" && !ccred.empty()) {
    if (ccred == "KINAIYA_PROVIDER_P02_API_KEY" && profile_has_key("p02")) {
      st->conv_cred_mode = "keep";
      st->conv_secret.clear();
    } else {
      st->conv_cred_mode = "env_ref";
      st->conv_secret = ccred;
    }
  }

  std::string da = defs->GetString("decisions_adapter");
  std::string dep = defs->GetString("decisions_endpoint");
  std::string dmod = defs->GetString("decisions_model");
  bool dac = (defs->GetString("decisions_allow_cloud") == "yes");
  std::string dcred = defs->GetString("decisions_credential_env");
  if (!da.empty()) st->dec_adapter = da;
  if (!dep.empty()) st->dec_endpoint = dep;
  if (!dmod.empty()) st->dec_model = dmod;
  st->dec_allow_cloud = dac;
  if (!dcred.empty()) {
    if (dcred == "KINAIYA_PROVIDER_P03_API_KEY" && profile_has_key("p03")) {
      st->dec_cred_mode = "keep";
      st->dec_secret.clear();
    } else {
      st->dec_cred_mode = "env_ref";
      st->dec_secret = dcred;
    }
  }
}

void BuildPage(WizardState* st, bool reset_fade) {
  ::SendMessageW(st->hwnd, WM_SETREDRAW, FALSE, 0);
  DestroyPageControls(st);
  if (reset_fade) {
    st->page_enter_ms = ::GetTickCount64();
  }

  if (st->page == WizardPage::kHero) {
    AddOwnerBtn(st, L"Stable", 416, 486, 100, 28, kIdHeroChanStable);
    AddOwnerBtn(st, L"Nightly", 524, 486, 100, 28, kIdHeroChanNightly);
    AddOwnerBtn(st, L"Quick Setup", 390, 526, 260, 48, kIdHeroQuickBtn);
    AddOwnerBtn(st, L"Custom Installation", 360, 586, 165, 28, kIdHeroCustomBtn);
    AddOwnerBtn(st, L"Already installed? Locate", 535, 586, 185, 28, kIdHeroLocateBtn);
  } else if (st->page == WizardPage::kCustomInstallModal) {
    AddCtrl(st, L"STATIC", L"Custom Installation",
            SS_LEFT, 0, kModalX, 94, 340, 28, kIdPageHeader, st->title_font);
    AddOwnerBtn(st, L"Back", kModalRight - 96, 94, 72, 28, kIdCustomCloseBtn);

    AddCtrl(st, L"STATIC", L"Release Channel", SS_LEFT, 0, kModalX, 136, 160, 22, 0, st->section_font);
    HWND rb_stable = AddCtrl(st, L"BUTTON", L"Stable (Recommended)",
                             BS_AUTORADIOBUTTON | WS_GROUP, 0, kModalX, 166, 200, 24, kIdChanStable);
    HWND rb_nightly = AddCtrl(st, L"BUTTON", L"Nightly (Experimental)",
                              BS_AUTORADIOBUTTON, 0, kModalX + 210, 166, 210, 24, kIdChanNightly);
    ::SendMessageW(st->opts.channel == "nightly" ? rb_nightly : rb_stable,
                   BM_SETCHECK, BST_CHECKED, 0);
    AddOwnerBtn(st, L"Check Release", kModalX + 544, 162, 160, 30, kIdResolveBtn);

    std::wstring rel_msg;
    if (st->busy) {
      rel_msg = st->opts.bundle_dir.empty()
                    ? L"Resolving official GitHub release manifest..."
                    : L"Verifying offline release bundle manifest and SHA-256 checksums...";
    } else if (st->release.ok) {
      rel_msg = L"Version: " + Utf8ToW(st->release.version) +
                L"  |  SHA: " + Utf8ToW(st->release.source_sha.substr(0, 12)) +
                L"  |  Source: " +
                std::to_wstring(st->release.source_artifact.size / (1024 * 1024)) +
                L" MiB\r\nTrust: " +
                (st->opts.bundle_dir.empty()
                     ? L"Official GitHub HTTPS + BCrypt SHA-256 verification"
                     : L"Verified offline bundle + BCrypt SHA-256 verification");
    } else if (!st->release.error.empty()) {
      rel_msg = L"Release unavailable: " + Utf8ToW(st->release.error);
    } else {
      rel_msg = L"Click 'Check Release' to verify official release manifest.";
    }
    AddCtrl(st, L"EDIT", rel_msg.c_str(), ES_MULTILINE | ES_READONLY | WS_BORDER,
            0, kModalX, 202, kModalW, 56, kIdReleaseInfo, st->mono_font);

    AddCtrl(st, L"STATIC", L"Disjoint Directories", SS_LEFT, 0, kModalX, 272, 200, 22, 0, st->section_font);
    AddCtrl(st, L"STATIC", L"Recommended: %LOCALAPPDATA%\\Kinaiya", SS_LEFT, 0,
            kModalX + 200, 274, 280, 20, kIdRecBadge, st->small_font, true);
    AddCtrl(st, L"STATIC", FormatFreeDiskLabel(st->opts.layout.install).c_str(), SS_RIGHT, 0,
            kModalX + 490, 274, 214, 20, kIdCustomDiskLabel, st->small_font, true);

    AddCtrl(st, L"STATIC", L"Install Directory:", SS_LEFT, 0, kModalX, 310, 145, 22, 0, st->small_font, true);
    AddCtrl(st, L"EDIT", st->opts.layout.install.c_str(), ES_AUTOHSCROLL | WS_BORDER,
            0, kModalX + 150, 306, 456, 28, kIdEditInstall, st->mono_font);
    AddOwnerBtn(st, L"Browse...", kModalX + 616, 306, 88, 28, kIdBrowseInstall);

    AddCtrl(st, L"STATIC", L"Private Data Dir:", SS_LEFT, 0, kModalX, 350, 145, 22, 0, st->small_font, true);
    AddCtrl(st, L"EDIT", st->opts.layout.data.c_str(), ES_AUTOHSCROLL | WS_BORDER,
            0, kModalX + 150, 346, 456, 28, kIdEditData, st->mono_font);
    AddOwnerBtn(st, L"Browse...", kModalX + 616, 346, 88, 28, kIdBrowseData);

    AddCtrl(st, L"STATIC", L"Workspace Dir:", SS_LEFT, 0, kModalX, 390, 145, 22, 0, st->small_font, true);
    AddCtrl(st, L"EDIT", st->opts.layout.workspace.c_str(), ES_AUTOHSCROLL | WS_BORDER,
            0, kModalX + 150, 386, 456, 28, kIdEditWorkspace, st->mono_font);
    AddOwnerBtn(st, L"Browse...", kModalX + 616, 386, 88, 28, kIdBrowseWorkspace);

    HWND chk = AddCtrl(st, L"BUTTON", L"Create Desktop shortcut (Start Menu shortcut is always added)",
                       BS_AUTOCHECKBOX, 0, kModalX, 434, 540, 24, kIdChkDesktopShortcut);
    if (st->opts.desktop_shortcut) {
      ::SendMessageW(chk, BM_SETCHECK, BST_CHECKED, 0);
    }

    AddCtrl(st, L"STATIC", L"Offline Bundle (opt):", SS_LEFT, 0,
            kModalX, 472, 145, 22, 0, st->small_font, true);
    AddCtrl(st, L"EDIT", st->opts.bundle_dir.c_str(), ES_AUTOHSCROLL | WS_BORDER,
            0, kModalX + 150, 468, 376, 28, kIdEditBundle, st->mono_font);
    AddOwnerBtn(st, L"Browse...", kModalX + 534, 468, 88, 28, kIdBrowseBundle);
    AddOwnerBtn(st, L"Clear", kModalX + 630, 468, 74, 28, kIdClearBundle);
    AddCtrl(st, L"STATIC",
            L"Leave blank for official GitHub HTTPS, or browse to a verified folder containing release-manifest.json.",
            SS_LEFT, 0, kModalX + 150, 502, 554, 20, 0, st->micro_font, true);

    AddOwnerBtn(st, L"Already installed? Locate...", kModalX, 558, 210, 36, kIdLocateExistingBtn);
    AddOwnerBtn(st, L"Install Kinaiya", kModalX + 494, 556, 210, 40, kIdCustomInstallGoBtn);
  } else if (st->page == WizardPage::kStaging) {
    std::wstring pct_title = L"Installing Kinaiya: " + std::to_wstring(st->stage_percent) + L"%";
    if (st->staged_ok) pct_title = L"Installation Complete — 100%";
    AddCtrl(st, L"STATIC", pct_title.c_str(), SS_LEFT, 0,
            168, 432, 400, 28, kIdStagePctLabel, st->title_font);
    AddCtrl(st, L"STATIC", Utf8ToW(st->stage_status_text).c_str(), SS_LEFT, 0,
            168, 464, 704, 22, kIdStageStatus, st->small_font, true);
    AddCtrl(st, L"STATIC", L"", SS_OWNERDRAW, 0, 168, 492, 704, 14, kIdStageBar);
    AddCtrl(st, L"EDIT", Utf8ToW(st->stage_log_text).c_str(),
            ES_MULTILINE | ES_READONLY | WS_VSCROLL | WS_BORDER,
            0, 168, 516, 704, 60, kIdStageLog, st->mono_font);

    HWND b_cont = AddOwnerBtn(st, L"Continue to Guided Setup >", 622, 586, 250, 36, kIdStageContinueBtn);
    HWND b_open = AddOwnerBtn(st, L"Complete and Open", 422, 586, 188, 36, kIdStageFinishBtn);
    ::ShowWindow(b_cont, st->staged_ok ? SW_SHOW : SW_HIDE);
    ::ShowWindow(b_open, st->staged_ok ? SW_SHOW : SW_HIDE);
  } else if (st->page == WizardPage::kCardPreflight) {
    AddCtrl(st, L"STATIC", L"Step 1 of 5 · Host Environment & Preflight",
            SS_LEFT, 0, kS2X, 94, kS2W, 28, kIdPageHeader, st->title_font);
    AddCtrl(st, L"STATIC",
            L"Verifying unprivileged execution, Windows 11 x86_64, Python 3.11-3.14, disk space, and Win32 AppContainer isolation.",
            SS_LEFT, 0, kS2X, 128, kS2W, 38, kIdPageSubtitle, st->small_font, true);

    std::wstring status;
    if (st->busy) {
      status = L"Running host preflight & Win32 AppContainer sandbox probe (Step A)...";
    } else if (st->preflight.ok) {
      status = L"[PASS] Unprivileged per-user token (elevation refused)\r\n"
               L"[PASS] Windows 11 x86_64 (Build " +
               std::to_wstring(st->preflight.windows_build) + L")\r\n" +
               L"[PASS] Qualified Python " + Utf8ToW(st->preflight.python.version) + L" (" +
               st->preflight.python.executable + L")\r\n" +
               L"[PASS] " + FormatFreeDiskLabel(st->opts.layout.install) + L" (>= 1 GiB required)\r\n" +
               L"[PASS] Workspace: " + st->opts.layout.workspace + L"\r\n" +
               L"[PASS] Step A Win32 AppContainer probe (no-op OK, canary denied, socket denied)";
    } else {
      status = L"[FAIL] " + Utf8ToW(st->preflight.error);
    }
    AddCtrl(st, L"EDIT", status.c_str(),
            ES_MULTILINE | ES_READONLY | WS_BORDER, 0,
            kS2X, 180, kS2W, 220, kIdPreflightText, st->mono_font);

    AddOwnerBtn(st, L"Re-check Preflight", kS2X, 418, 175, 34, kIdRecheckBtn);
    AddOwnerBtn(st, L"python.org Download", kS2X + 185, 418, 195, 34, kIdPythonOrgBtn);
    AddOwnerBtn(st, L"Select python.exe...", kS2X + 390, 418, 195, 34, kIdBrowsePythonBtn);
  } else if (st->page == WizardPage::kCardSubsystems) {
    AddCtrl(st, L"STATIC", L"Step 2 of 5 · Subsystems & Roles",
            SS_LEFT, 0, kS2X, 94, kS2W, 28, kIdPageHeader, st->title_font);
    AddCtrl(st, L"STATIC",
            L"Choose which independent services to run. Converse always pairs with Decisions (D51/D53).",
            SS_LEFT, 0, kS2X, 128, kS2W, 24, kIdPageSubtitle, st->small_font, true);

    HWND r_all = AddCtrl(st, L"BUTTON",
                         L"Both Agent & Converse (Recommended) — Session + Agent + Converse + Decisions",
                         BS_AUTORADIOBUTTON | WS_GROUP, 0, kS2X, 172, kS2W, 26, kIdTopoAll);
    HWND chk_reuse = AddCtrl(st, L"BUTTON",
                             L"Reuse Agent provider settings for Converse (Decisions configured independently)",
                             BS_AUTOCHECKBOX, 0, kS2X + 26, 204, kS2W - 26, 24, kIdTopoReuseAgent);
    HWND r_agent = AddCtrl(st, L"BUTTON",
                           L"Agent only — Session + Agent (Converse & Decisions off)",
                           BS_AUTORADIOBUTTON, 0, kS2X, 242, kS2W, 26, kIdTopoAgent);
    HWND r_conv = AddCtrl(st, L"BUTTON",
                          L"Converse only — Session + Converse + Decisions (Agent off)",
                          BS_AUTORADIOBUTTON, 0, kS2X, 280, kS2W, 26, kIdTopoConverse);

    AddOwnerBtn(st,
                st->show_advanced_topo ? L"Hide Advanced Mix" : L"Show Advanced Mix",
                kS2X, 326, 200, 32, kIdTopoAdvancedToggle);

    HWND r_ad = AddCtrl(st, L"BUTTON", L"Agent + Decisions", BS_AUTORADIOBUTTON, 0,
                        kS2X + 24, 372, 260, 24, kIdTopoAgentDecisions);
    HWND r_do = AddCtrl(st, L"BUTTON", L"Decisions only", BS_AUTORADIOBUTTON, 0,
                        kS2X + 24, 402, 260, 24, kIdTopoDecisionsOnly);
    HWND r_co = AddCtrl(st, L"BUTTON", L"Core only (Session only)", BS_AUTORADIOBUTTON, 0,
                        kS2X + 24, 432, 280, 24, kIdTopoCoreOnly);
    int adv_vis = st->show_advanced_topo ? SW_SHOW : SW_HIDE;
    ::ShowWindow(r_ad, adv_vis);
    ::ShowWindow(r_do, adv_vis);
    ::ShowWindow(r_co, adv_vis);

    if (st->topo_agent && st->topo_converse && st->topo_decisions) {
      ::SendMessageW(r_all, BM_SETCHECK, BST_CHECKED, 0);
    } else if (st->topo_agent && !st->topo_converse && !st->topo_decisions) {
      ::SendMessageW(r_agent, BM_SETCHECK, BST_CHECKED, 0);
    } else if (!st->topo_agent && st->topo_converse && st->topo_decisions) {
      ::SendMessageW(r_conv, BM_SETCHECK, BST_CHECKED, 0);
    } else if (st->topo_agent && !st->topo_converse && st->topo_decisions) {
      ::SendMessageW(r_ad, BM_SETCHECK, BST_CHECKED, 0);
    } else if (!st->topo_agent && !st->topo_converse && st->topo_decisions) {
      ::SendMessageW(r_do, BM_SETCHECK, BST_CHECKED, 0);
    } else {
      ::SendMessageW(r_co, BM_SETCHECK, BST_CHECKED, 0);
    }
    ::SendMessageW(chk_reuse, BM_SETCHECK,
                   st->reuse_agent_for_converse ? BST_CHECKED : BST_UNCHECKED, 0);
  } else if (st->page == WizardPage::kCardVoicePipeline) {
    AddCtrl(st, L"STATIC", L"Step 3 of 5 · Voice Pipeline Mode",
            SS_LEFT, 0, kS2X, 94, kS2W, 28, kIdPageHeader, st->title_font);
    AddCtrl(st, L"STATIC",
            L"Select how Kinaiya handles speech capture and responses. Microphone is never auto-armed during setup.",
            SS_LEFT, 0, kS2X, 128, kS2W, 36, kIdPageSubtitle, st->small_font, true);

    HWND r_cas = AddCtrl(st, L"BUTTON",
                         L"Cascade / Modular (Recommended)",
                         BS_AUTORADIOBUTTON | WS_GROUP, 0, kS2X, 184, kS2W, 26, kIdVoiceCascade, st->section_font);
    AddCtrl(st, L"STATIC",
            L"Modular STT -> Decisions -> LLM -> TTS pipeline. Works locally (WASAPI / Whisper / Piper) or with any configured provider.",
            SS_LEFT, 0, kS2X + 24, 212, kS2W - 24, 38, 1461, st->small_font, true);

    HWND r_dup = AddCtrl(st, L"BUTTON",
                         L"Duplex / Native Audio (Experimental)",
                         BS_AUTORADIOBUTTON, 0, kS2X, 270, kS2W, 26, kIdVoiceDuplex, st->section_font);
    AddCtrl(st, L"STATIC",
            L"Experimental end-to-end streaming audio transport (D47-D50). Requires a compatible live duplex audio endpoint; falls back explicitly if unsupported.",
            SS_LEFT, 0, kS2X + 24, 298, kS2W - 24, 42, 1462, st->small_font, true);

    HWND r_txt = AddCtrl(st, L"BUTTON",
                         L"Text-only",
                         BS_AUTORADIOBUTTON, 0, kS2X, 360, kS2W, 26, kIdVoiceTextOnly, st->section_font);
    AddCtrl(st, L"STATIC",
            L"Disables voice capture and TTS synthesis completely. All interactions remain text-only.",
            SS_LEFT, 0, kS2X + 24, 388, kS2W - 24, 36, 1463, st->small_font, true);

    if (st->voice_pipeline == "duplex_experimental") {
      ::SendMessageW(r_dup, BM_SETCHECK, BST_CHECKED, 0);
    } else if (st->voice_pipeline == "text_only") {
      ::SendMessageW(r_txt, BM_SETCHECK, BST_CHECKED, 0);
    } else {
      ::SendMessageW(r_cas, BM_SETCHECK, BST_CHECKED, 0);
    }
  } else if (st->page == WizardPage::kCardProviders) {
    AddCtrl(st, L"STATIC", L"Step 4 of 5 · Providers, Models & Credentials",
            SS_LEFT, 0, kS2X, 94, kS2W, 28, kIdPageHeader, st->title_font);

    // Role sub-tabs
    HWND t_ag = AddOwnerBtn(st, st->prov_tab == 0 ? L"[ Agent (p01) ]" : L"Agent (p01)",
                            kS2X, 134, 145, 30, kIdProvTabAgent);
    HWND t_co = AddOwnerBtn(st, st->prov_tab == 1 ? L"[ Converse (p02) ]" : L"Converse (p02)",
                            kS2X + 155, 134, 160, 30, kIdProvTabConverse);
    HWND t_de = AddOwnerBtn(st, st->prov_tab == 2 ? L"[ Decisions (p03) ]" : L"Decisions (p03)",
                            kS2X + 325, 134, 165, 30, kIdProvTabDecisions);
    ::EnableWindow(t_ag, st->topo_agent ? TRUE : FALSE);
    ::EnableWindow(t_co, st->topo_converse ? TRUE : FALSE);
    ::EnableWindow(t_de, st->topo_decisions ? TRUE : FALSE);

    if (st->prov_tab == 0 && st->topo_agent) {
      AddCtrl(st, L"STATIC", L"Preset:", SS_LEFT, 0, kS2X, 184, 135, 22, 0, st->small_font, true);
      HWND cb_preset = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                               kS2X + 140, 180, 470, 140, kIdAgentPreset);
      ::SendMessageW(cb_preset, CB_ADDSTRING, 0,
                     reinterpret_cast<LPARAM>(L"LM Studio · Local-only (127.0.0.1:1234/v1)"));
      ::SendMessageW(cb_preset, CB_ADDSTRING, 0,
                     reinterpret_cast<LPARAM>(L"Meta / Muse · Cloud disclosed (HTTPS + Key)"));
      ::SendMessageW(cb_preset, CB_ADDSTRING, 0,
                     reinterpret_cast<LPARAM>(L"OpenRouter · Cloud disclosed (HTTPS + Key)"));
      ::SendMessageW(cb_preset, CB_ADDSTRING, 0,
                     reinterpret_cast<LPARAM>(L"Custom HTTPS Endpoint · Cloud disclosed"));
      ::SendMessageW(cb_preset, CB_SETCURSEL, st->agent_adapter == "meta" ? 1 : 0, 0);

      AddCtrl(st, L"STATIC", L"Adapter:", SS_LEFT, 0, kS2X, 224, 135, 22, 0, st->small_font, true);
      HWND cb_ad = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                           kS2X + 140, 220, 160, 100, kIdAgentAdapter);
      ::SendMessageW(cb_ad, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"lmstudio"));
      ::SendMessageW(cb_ad, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"meta"));
      ::SendMessageW(cb_ad, CB_SETCURSEL, st->agent_adapter == "meta" ? 1 : 0, 0);
      AddCtrl(st, L"STATIC",
              st->agent_allow_cloud ? L"Badge: Cloud disclosed" : L"Badge: Local-only (no cloud egress)",
              SS_LEFT, 0, kS2X + 312, 224, 298, 22, kIdAgentHint, st->small_font, true);

      AddCtrl(st, L"STATIC", L"Endpoint URL:", SS_LEFT, 0, kS2X, 264, 135, 22, 0, st->small_font, true);
      AddCtrl(st, L"EDIT", Utf8ToW(st->agent_endpoint).c_str(), ES_AUTOHSCROLL | WS_BORDER,
              0, kS2X + 140, 260, 470, 26, kIdAgentEndpoint, st->mono_font);

      HWND chk_cloud = AddCtrl(st, L"BUTTON",
                               L"Allow disclosure of authorized content to this remote/cloud provider",
                               BS_AUTOCHECKBOX, 0, kS2X + 140, 296, 470, 24, kIdAgentCloudConsent);
      ::SendMessageW(chk_cloud, BM_SETCHECK,
                     st->agent_allow_cloud ? BST_CHECKED : BST_UNCHECKED, 0);

      AddCtrl(st, L"STATIC", L"Credential Mode:", SS_LEFT, 0, kS2X, 336, 135, 22, 0, st->small_font, true);
      HWND cb_cm = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                           kS2X + 140, 332, 180, 120, kIdAgentCredMode);
      ::SendMessageW(cb_cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"none"));
      ::SendMessageW(cb_cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"save_env"));
      ::SendMessageW(cb_cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"env_ref"));
      ::SendMessageW(cb_cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"keep"));
      int cm_idx = (st->agent_cred_mode == "save_env") ? 1 : (st->agent_cred_mode == "env_ref" ? 2 : (st->agent_cred_mode == "keep" ? 3 : 0));
      ::SendMessageW(cb_cm, CB_SETCURSEL, cm_idx, 0);

      AddCtrl(st, L"STATIC", L"API Key / Env:", SS_LEFT, 0, kS2X, 376, 135, 22, 0, st->small_font, true);
      AddCtrl(st, L"EDIT", Utf8ToW(st->agent_secret_or_env).c_str(),
              ES_AUTOHSCROLL | ES_PASSWORD | WS_BORDER,
              0, kS2X + 140, 372, 470, 26, kIdAgentSecret, st->mono_font);

      AddCtrl(st, L"STATIC", L"Model ID:", SS_LEFT, 0, kS2X, 416, 135, 22, 0, st->small_font, true);
      HWND cb_model = AddCtrl(st, L"COMBOBOX", Utf8ToW(st->agent_model).c_str(),
                              CBS_DROPDOWN | CBS_AUTOHSCROLL | WS_VSCROLL,
                              0, kS2X + 140, 412, 320, 160, kIdAgentModel, st->mono_font);
      for (const auto& m : st->discovered_models) {
        ::SendMessageW(cb_model, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(Utf8ToW(m).c_str()));
      }
      ::SetWindowTextW(cb_model, Utf8ToW(st->agent_model).c_str());
      AddOwnerBtn(st, L"Discover Models", kS2X + 468, 412, 142, 28, kIdAgentDiscoverBtn);

      AddCtrl(st, L"STATIC", L"Reasoning:", SS_LEFT, 0, kS2X, 456, 135, 22, 0, st->small_font, true);
      HWND cb_re = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                           kS2X + 140, 452, 160, 120, kIdAgentReasoning);
      ::SendMessageW(cb_re, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"none"));
      ::SendMessageW(cb_re, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"low"));
      ::SendMessageW(cb_re, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"medium"));
      ::SendMessageW(cb_re, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"high"));
      int re_idx = st->agent_reasoning == "low" ? 1 : (st->agent_reasoning == "medium" ? 2 : (st->agent_reasoning == "high" ? 3 : 0));
      ::SendMessageW(cb_re, CB_SETCURSEL, re_idx, 0);
      if (st->agent_adapter == "lmstudio") {
        ::EnableWindow(chk_cloud, FALSE);
        ::EnableWindow(cb_cm, FALSE);
        ::EnableWindow(::GetDlgItem(st->hwnd, kIdAgentSecret), FALSE);
        ::EnableWindow(cb_re, FALSE);
      }
    } else if (st->prov_tab == 1 && st->topo_converse) {
      AddCtrl(st, L"STATIC", L"Converse Adapter:", SS_LEFT, 0, kS2X, 184, 135, 22, 0, st->small_font, true);
      HWND cb = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                        kS2X + 140, 180, 160, 100, kIdConvAdapter);
      ::SendMessageW(cb, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"lmstudio"));
      ::SendMessageW(cb, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"compatible"));
      ::SendMessageW(cb, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"meta"));
      int idx = st->conv_adapter == "compatible" ? 1 : (st->conv_adapter == "meta" ? 2 : 0);
      ::SendMessageW(cb, CB_SETCURSEL, idx, 0);
      AddCtrl(st, L"STATIC",
              st->conv_allow_cloud ? L"Badge: Cloud disclosed" : L"Badge: Local-only",
              SS_LEFT, 0, kS2X + 312, 184, 298, 22, 1621, st->small_font, true);

      AddCtrl(st, L"STATIC", L"Endpoint URL:", SS_LEFT, 0, kS2X, 224, 135, 22, 0, st->small_font, true);
      AddCtrl(st, L"EDIT", Utf8ToW(st->conv_endpoint).c_str(), ES_AUTOHSCROLL | WS_BORDER,
              0, kS2X + 140, 220, 470, 26, kIdConvEndpoint, st->mono_font);

      HWND chk = AddCtrl(st, L"BUTTON", L"Allow disclosure of authorized content to this Converse provider",
                         BS_AUTOCHECKBOX, 0, kS2X + 140, 258, 470, 24, kIdConvCloud);
      ::SendMessageW(chk, BM_SETCHECK, st->conv_allow_cloud ? BST_CHECKED : BST_UNCHECKED, 0);

      AddCtrl(st, L"STATIC", L"Credential Mode:", SS_LEFT, 0, kS2X, 298, 135, 22, 0, st->small_font, true);
      HWND cm = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                        kS2X + 140, 294, 180, 120, kIdConvCredMode);
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"none"));
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"save_env"));
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"env_ref"));
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"keep"));
      int cmi = (st->conv_cred_mode == "save_env") ? 1 : (st->conv_cred_mode == "env_ref" ? 2 : (st->conv_cred_mode == "keep" ? 3 : 0));
      ::SendMessageW(cm, CB_SETCURSEL, cmi, 0);

      AddCtrl(st, L"STATIC", L"API Key / Env:", SS_LEFT, 0, kS2X, 338, 135, 22, 0, st->small_font, true);
      AddCtrl(st, L"EDIT", Utf8ToW(st->conv_secret).c_str(),
              ES_AUTOHSCROLL | ES_PASSWORD | WS_BORDER, 0,
              kS2X + 140, 334, 470, 26, kIdConvSecret, st->mono_font);

      AddCtrl(st, L"STATIC", L"Model ID:", SS_LEFT, 0, kS2X, 378, 135, 22, 0, st->small_font, true);
      HWND cb_m = AddCtrl(st, L"COMBOBOX", Utf8ToW(st->conv_model).c_str(),
                          CBS_DROPDOWN | CBS_AUTOHSCROLL | WS_VSCROLL,
                          0, kS2X + 140, 374, 320, 160, kIdConvModel, st->mono_font);
      for (const auto& m : st->conv_discovered_models) {
        ::SendMessageW(cb_m, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(Utf8ToW(m).c_str()));
      }
      ::SetWindowTextW(cb_m, Utf8ToW(st->conv_model).c_str());
      AddOwnerBtn(st, L"Discover Models", kS2X + 468, 374, 142, 28, kIdConvDiscoverBtn);
    } else if (st->prov_tab == 2 && st->topo_decisions) {
      AddCtrl(st, L"STATIC", L"Decisions Adapter:", SS_LEFT, 0, kS2X, 184, 135, 22, 0, st->small_font, true);
      HWND cb = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                        kS2X + 140, 180, 160, 120, kIdDecAdapter);
      ::SendMessageW(cb, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"compatible"));
      ::SendMessageW(cb, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"laya"));
      ::SendMessageW(cb, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"native_d1"));
      ::SendMessageW(cb, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"meta"));
      int idx = st->dec_adapter == "laya" ? 1 : (st->dec_adapter == "native_d1" ? 2 : (st->dec_adapter == "meta" ? 3 : 0));
      ::SendMessageW(cb, CB_SETCURSEL, idx, 0);
      AddCtrl(st, L"STATIC",
              st->dec_allow_cloud ? L"Badge: Cloud disclosed" : L"Badge: Local-only (independent model required)",
              SS_LEFT, 0, kS2X + 312, 184, 298, 22, 1622, st->small_font, true);

      AddCtrl(st, L"STATIC", L"Endpoint URL:", SS_LEFT, 0, kS2X, 224, 135, 22, 0, st->small_font, true);
      AddCtrl(st, L"EDIT", Utf8ToW(st->dec_endpoint).c_str(), ES_AUTOHSCROLL | WS_BORDER,
              0, kS2X + 140, 220, 470, 26, kIdDecEndpoint, st->mono_font);

      HWND chk = AddCtrl(st, L"BUTTON", L"Allow disclosure of authorized content to this Decisions provider",
                         BS_AUTOCHECKBOX, 0, kS2X + 140, 258, 470, 24, kIdDecCloud);
      ::SendMessageW(chk, BM_SETCHECK, st->dec_allow_cloud ? BST_CHECKED : BST_UNCHECKED, 0);

      AddCtrl(st, L"STATIC", L"Credential Mode:", SS_LEFT, 0, kS2X, 298, 135, 22, 0, st->small_font, true);
      HWND cm = AddCtrl(st, L"COMBOBOX", L"", CBS_DROPDOWNLIST | WS_VSCROLL, 0,
                        kS2X + 140, 294, 180, 120, kIdDecCredMode);
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"none"));
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"save_env"));
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"env_ref"));
      ::SendMessageW(cm, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(L"keep"));
      int dmi = (st->dec_cred_mode == "save_env") ? 1 : (st->dec_cred_mode == "env_ref" ? 2 : (st->dec_cred_mode == "keep" ? 3 : 0));
      ::SendMessageW(cm, CB_SETCURSEL, dmi, 0);

      AddCtrl(st, L"STATIC", L"API Key / Env:", SS_LEFT, 0, kS2X, 338, 135, 22, 0, st->small_font, true);
      AddCtrl(st, L"EDIT", Utf8ToW(st->dec_secret).c_str(),
              ES_AUTOHSCROLL | ES_PASSWORD | WS_BORDER, 0,
              kS2X + 140, 334, 470, 26, kIdDecSecret, st->mono_font);

      AddCtrl(st, L"STATIC", L"Model ID:", SS_LEFT, 0, kS2X, 378, 135, 22, 0, st->small_font, true);
      HWND cb_m = AddCtrl(st, L"COMBOBOX", Utf8ToW(st->dec_model).c_str(),
                          CBS_DROPDOWN | CBS_AUTOHSCROLL | WS_VSCROLL,
                          0, kS2X + 140, 374, 320, 160, kIdDecModel, st->mono_font);
      for (const auto& m : st->dec_discovered_models) {
        ::SendMessageW(cb_m, CB_ADDSTRING, 0, reinterpret_cast<LPARAM>(Utf8ToW(m).c_str()));
      }
      ::SetWindowTextW(cb_m, Utf8ToW(st->dec_model).c_str());
      AddOwnerBtn(st, L"Discover Models", kS2X + 468, 374, 142, 28, kIdDecDiscoverBtn);
    } else {
      AddCtrl(st, L"STATIC", L"This role is disabled in your selected topology (Step 2).",
              SS_LEFT, 0, kS2X, 210, kS2W, 28, 0, st->ui_font, true);
    }
  } else if (st->page == WizardPage::kCardPairingAndFinish) {
    AddCtrl(st, L"STATIC", L"Step 5 of 5 · Phone Companion App & Finish",
            SS_LEFT, 0, kS2X, 94, kS2W, 28, kIdPageHeader, st->title_font);

    AddCtrl(st, L"STATIC", L"Pair a Phone Companion App? (Android / iOS)",
            SS_LEFT, 0, kS2X, 134, kS2W, 24, 0, st->section_font);
    AddOwnerBtn(st, L"Generate One-Time Pairing Code", kS2X, 166, 280, 34, kIdPairGenerateBtn);
    AddCtrl(st, L"EDIT",
            st->pairing_code.empty() ? L"---- ----" : Utf8ToW(st->pairing_code).c_str(),
            ES_CENTER | ES_READONLY | WS_BORDER, 0,
            kS2X + 292, 166, 200, 34, kIdPairCodeEdit, st->code_font);
    HWND b_copy = AddOwnerBtn(st, L"Copy", kS2X + 502, 166, 108, 34, kIdPairCopyBtn);
    ::EnableWindow(b_copy, st->pairing_code.empty() ? FALSE : TRUE);

    std::wstring pair_info =
        st->pairing_code.empty()
            ? L"One-time 5-minute code for mobile pairing over your trusted LAN / Tailscale."
            : (L"Expires in 5 min · Open Kinaiya Mobile -> Pair Host -> " +
               Utf8ToW(st->pairing_session_url));
    AddCtrl(st, L"STATIC", pair_info.c_str(), SS_LEFT, 0,
            kS2X, 208, kS2W, 22, kIdPairHostLabel, st->small_font, true);
    HWND chk_skip = AddCtrl(st, L"BUTTON", L"Skip for now (pair anytime in Options)",
                            BS_AUTOCHECKBOX, 0, kS2X, 234, 340, 22, kIdPairSkipChk);
    ::SendMessageW(chk_skip, BM_SETCHECK,
                   st->pairing_skip ? BST_CHECKED : BST_UNCHECKED, 0);

    std::wstring summary =
        L"Topology: Agent=" + std::wstring(st->topo_agent ? L"on" : L"off") +
        L" · Converse=" + (st->topo_converse ? L"on" : L"off") +
        L" · Decisions=" + (st->topo_decisions ? L"on" : L"off") +
        L" · Voice=" + Utf8ToW(st->voice_pipeline);
    if (st->topo_agent) {
      summary += L"\r\nAgent: " + Utf8ToW(st->agent_adapter) + L" @ " +
                 Utf8ToW(st->agent_endpoint) + L" (" + Utf8ToW(st->agent_model) + L")";
    }
    if (st->topo_converse) {
      summary += L"\r\nConverse: " + Utf8ToW(st->conv_adapter) + L" (" +
                 Utf8ToW(st->conv_model) + L")";
    }
    if (st->topo_decisions) {
      summary += L"\r\nDecisions: " + Utf8ToW(st->dec_adapter) + L" (" +
                 Utf8ToW(st->dec_model) + L")";
    }
    AddCtrl(st, L"EDIT", summary.c_str(), ES_MULTILINE | ES_READONLY | WS_BORDER,
            0, kS2X, 268, kS2W, 84, kIdReviewSummary, st->mono_font);

    AddOwnerBtn(st, L"Test Connection (/models)", kS2X, 364, 210, 32, kIdProbeMetaBtn);
    AddOwnerBtn(st, L"Minimal 1-Token Probe", kS2X + 220, 364, 200, 32, kIdProbeInfBtn);

    AddCtrl(st, L"EDIT", Utf8ToW(st->probe_status_text).c_str(),
            ES_MULTILINE | ES_READONLY | WS_BORDER, 0,
            kS2X, 406, kS2W, 66, kIdProbeStatus, st->mono_font);

    AddOwnerBtn(st, L"Save & Launch Kinaiya", kS2X, 488, 250, 42, kIdSaveAndLaunchBtn);
  } else if (st->page == WizardPage::kSettingsModal) {
    AddCtrl(st, L"STATIC", L"Kinaiya Settings & Maintenance",
            SS_LEFT, 0, kModalX, 94, 420, 28, kIdPageHeader, st->title_font);
    AddOwnerBtn(st, L"Close", kModalRight - 96, 94, 72, 28, kIdSetCloseBtn);

    AddOwnerBtn(st, st->settings_tab == 0 ? L"[ Host Info ]" : L"Host Info",
                kModalX, 136, 150, 30, kIdSetTabInfo);
    AddOwnerBtn(st, st->settings_tab == 1 ? L"[ Maintenance & Repair ]" : L"Maintenance & Repair",
                kModalX + 160, 136, 210, 30, kIdSetTabMaint);

    if (st->settings_tab == 0) {
      std::wstring info = L"Install Directory:   " + st->opts.layout.install +
                          L"\r\nPrivate Data Dir:    " + st->opts.layout.data +
                          L"\r\nConfig File:         " + st->opts.layout.config +
                          L"\r\nAuthorized Workspace:" + st->opts.layout.workspace +
                          L"\r\nChannel:             " + Utf8ToW(st->opts.channel) +
                          (st->release.ok ? (L"\r\nVersion:             " + Utf8ToW(st->release.version)) : L"") +
                          L"\r\nStatus:              " +
                          (st->opts.installed_mode ? L"Installed" : L"Not yet staged");
      AddCtrl(st, L"EDIT", info.c_str(), ES_MULTILINE | ES_READONLY | WS_BORDER,
              0, kModalX, 184, kModalW, 180, kIdMaintInfo, st->mono_font);

      HWND b_launch = AddOwnerBtn(st, L"Launch Kinaiya Desktop", kModalX, 384, 220, 38, kIdMaintLaunchBtn);
      ::EnableWindow(b_launch, st->opts.installed_mode ? TRUE : FALSE);
      HWND b_wiz = AddOwnerBtn(st, L"Run Guided Setup Wizard", kModalX + 232, 384, 220, 38, kIdMaintWizardBtn);
      ::EnableWindow(b_wiz, st->opts.installed_mode ? TRUE : FALSE);
    } else {
      AddOwnerBtn(st, L"Check for Updates", kModalX, 182, 168, 32, kIdMaintUpdateBtn);
      AddOwnerBtn(st, L"Quick Fix / Recover", kModalX + 178, 182, 168, 32, kIdMaintRecoverBtn);
      AddOwnerBtn(st, L"Diagnostics (Doctor)", kModalX + 356, 182, 168, 32, kIdMaintDoctorBtn);
      AddOwnerBtn(st, L"View Install Log", kModalX + 534, 182, 170, 32, kIdMaintLogBtn);

      AddCtrl(st, L"STATIC", L"Rollback Generation (32-hex):", SS_LEFT, 0,
              kModalX, 232, 220, 22, 0, st->small_font, true);
      AddCtrl(st, L"EDIT", L"", ES_AUTOHSCROLL | WS_BORDER, 0,
              kModalX + 225, 228, 230, 26, kIdMaintRollbackEdit, st->mono_font);
      AddOwnerBtn(st, L"Rollback", kModalX + 464, 228, 100, 26, kIdMaintRollbackBtn);
      AddOwnerBtn(st, L"Uninstall...", kModalX + 574, 228, 130, 26, kIdMaintUninstallBtn);

      AddCtrl(st, L"EDIT", Utf8ToW(st->maint_output_text).c_str(),
              ES_MULTILINE | ES_READONLY | WS_VSCROLL | WS_BORDER | ES_AUTOVSCROLL,
              0, kModalX, 268, kModalW, 332, kIdMaintOutput, st->mono_font);
    }
  } else if (st->page == WizardPage::kUninstallConfirm) {
    AddCtrl(st, L"STATIC", L"Uninstall Kinaiya",
            SS_LEFT, 0, kModalX, 94, 420, 28, kIdPageHeader, st->title_font);
    AddOwnerBtn(st, L"Back", kModalRight - 96, 94, 72, 28, kIdCustomCloseBtn);

    AddCtrl(st, L"STATIC",
            L"This removes staged Kinaiya generations, runtime virtual environment, desktop client, "
            L"and per-user Start Menu / Uninstall registrations.\r\n"
            L"Your Workspace folder is NEVER deleted.",
            SS_LEFT, 0, kModalX, 150, kModalW, 54, 0, st->ui_font);
    AddCtrl(st, L"BUTTON", L"Also delete private data, provider credentials, and config.json",
            BS_AUTOCHECKBOX, 0, kModalX, 220, kModalW, 24, kIdUninstDeleteDataChk);
    AddCtrl(st, L"STATIC", L"If deleting private data, type DELETE below to confirm:",
            SS_LEFT, 0, kModalX, 260, kModalW, 22, 0, st->small_font, true);
    AddCtrl(st, L"EDIT", L"", ES_AUTOHSCROLL | WS_BORDER, 0,
            kModalX, 288, 250, 28, kIdUninstConfirmEdit, st->mono_font);
    AddOwnerBtn(st, L"Uninstall Now", kModalX, 340, 200, 38, kIdUninstExecuteBtn);
  }

  RefreshNavButtons(st, false);
  ::SendMessageW(st->hwnd, WM_SETREDRAW, TRUE, 0);
  ::RedrawWindow(st->hwnd, nullptr, nullptr,
                 RDW_INVALIDATE | RDW_ALLCHILDREN | RDW_UPDATENOW | RDW_NOERASE);
}

void PaintAnimatedCharacter(WizardState* st, Gdiplus::Graphics& g,
                            int draw_x, int draw_y, bool is_stage2, double elapsed_s) {
  Gdiplus::Bitmap* frame = nullptr;
  std::vector<int> seq = {0, 0, 0, 0, 0, 2, 0, 0};
  int frame_ms = 280;

  if (st->page == WizardPage::kStaging) {
    seq = {0, 1, 2, 3, 2, 1};
    frame_ms = 300;
    size_t step = st->anim_enabled
                      ? static_cast<size_t>((elapsed_s * 1000.0) / static_cast<double>(frame_ms)) % seq.size()
                      : 0;
    frame = st->activity_frames[static_cast<size_t>(seq[step])].get();
  } else if (st->page == WizardPage::kCardSubsystems || st->page == WizardPage::kCardProviders) {
    seq = {8, 9, 10, 11, 10, 9};
    frame_ms = 300;
    size_t step = st->anim_enabled
                      ? static_cast<size_t>((elapsed_s * 1000.0) / static_cast<double>(frame_ms)) % seq.size()
                      : 0;
    frame = st->core_frames[static_cast<size_t>(seq[step])].get();
  } else if (st->page == WizardPage::kCardVoicePipeline) {
    seq = {4, 5, 6, 7, 6, 5};
    frame_ms = 250;
    size_t step = st->anim_enabled
                      ? static_cast<size_t>((elapsed_s * 1000.0) / static_cast<double>(frame_ms)) % seq.size()
                      : 0;
    frame = st->core_frames[static_cast<size_t>(seq[step])].get();
  } else if (st->page == WizardPage::kCardPairingAndFinish) {
    seq = {12, 13, 14, 15, 14, 13};
    frame_ms = 160;
    size_t step = st->anim_enabled
                      ? static_cast<size_t>((elapsed_s * 1000.0) / static_cast<double>(frame_ms)) % seq.size()
                      : 0;
    frame = st->core_frames[static_cast<size_t>(seq[step])].get();
  } else {
    size_t step = st->anim_enabled
                      ? static_cast<size_t>((elapsed_s * 1000.0) / static_cast<double>(frame_ms)) % seq.size()
                      : 0;
    int idx = seq[step];
    frame = is_stage2 ? st->seated_s2_frames[static_cast<size_t>(idx)].get()
                      : st->seated_hero_frames[static_cast<size_t>(idx)].get();
  }

  if (frame == nullptr) return;
  int bob = st->anim_enabled ? static_cast<int>(std::lround(std::sin(elapsed_s * 2.1) * st->S(3))) : 0;
  g.DrawImage(frame, draw_x, draw_y + bob);
}

void PaintMoonlitWindow(WizardState* st, HDC hdc) {
  RECT rc{};
  ::GetClientRect(st->hwnd, &rc);
  int cw = rc.right - rc.left;
  int ch = rc.bottom - rc.top;
  if (cw <= 0 || ch <= 0) return;

  EnsureStaticBackgroundCache(st, cw, ch);
  if (st->bg_bits == nullptr || st->back_bits == nullptr || st->back_dc == nullptr) return;

  ULONGLONG now_ms = ::GetTickCount64();
  double elapsed_s = static_cast<double>(now_ms - st->anim_start_ms) / 1000.0;
  double fade_t = st->anim_enabled
                      ? std::min(1.0, static_cast<double>(now_ms - st->page_enter_ms) / 160.0)
                      : 1.0;

  bool is_stage2 = (st->page == WizardPage::kCardPreflight ||
                    st->page == WizardPage::kCardSubsystems ||
                    st->page == WizardPage::kCardVoicePipeline ||
                    st->page == WizardPage::kCardProviders ||
                    st->page == WizardPage::kCardPairingAndFinish);
  bool is_modal = (st->page == WizardPage::kCustomInstallModal ||
                   st->page == WizardPage::kSettingsModal ||
                   st->page == WizardPage::kUninstallConfirm);

  // 1. Copy pre-baked Moonlit backdrop + scrims + mascot + KINAIYA header in one blit
  std::memcpy(st->back_bits, st->bg_bits,
              static_cast<size_t>(cw) * static_cast<size_t>(ch) * 4u);

  // 2. Compose dynamic overlays inside scoped Gdiplus::Graphics before GDI DrawTextW
  {
    Gdiplus::Graphics g(st->back_dc);
    g.SetCompositingQuality(Gdiplus::CompositingQualityHighSpeed);
    g.SetInterpolationMode(Gdiplus::InterpolationModeNearestNeighbor);
    g.SetSmoothingMode(Gdiplus::SmoothingModeAntiAlias);

    if (st->anim_enabled && !is_modal) {
      struct Star { float x; float y; float phase; float sz; };
      static constexpr std::array<Star, 10> kStars = {{
          {0.14f, 0.16f, 0.2f, 2.2f}, {0.29f, 0.11f, 1.3f, 1.8f},
          {0.44f, 0.19f, 2.4f, 2.5f}, {0.63f, 0.13f, 0.9f, 2.0f},
          {0.78f, 0.21f, 3.1f, 2.4f}, {0.86f, 0.12f, 1.7f, 1.9f},
          {0.21f, 0.29f, 2.8f, 1.7f}, {0.54f, 0.26f, 0.5f, 2.1f},
          {0.71f, 0.30f, 1.9f, 1.6f}, {0.37f, 0.23f, 3.7f, 2.0f},
      }};
      for (const auto& s : kStars) {
        double pulse = 0.35 + 0.65 * (0.5 + 0.5 * std::sin(elapsed_s * 1.9 + s.phase));
        BYTE a = static_cast<BYTE>(pulse * 190.0);
        Gdiplus::SolidBrush sb(Gdiplus::Color(a, 180, 224, 255));
        float r = static_cast<float>(st->S(static_cast<int>(s.sz)));
        g.FillEllipse(&sb, s.x * cw, s.y * ch, r, r);
      }
      BYTE water_a = static_cast<BYTE>(18.0 + 14.0 * std::sin(elapsed_s * 1.3));
      Gdiplus::SolidBrush shimmer(Gdiplus::Color(water_a, 83, 174, 255));
      g.FillEllipse(&shimmer, cw * 0.28f, ch * 0.58f, cw * 0.44f, ch * 0.12f);
    }

    if (is_stage2) {
      PaintAnimatedCharacter(st, g, st->S(26), st->S(158), true, elapsed_s);
    } else if (st->page == WizardPage::kStaging) {
      PaintAnimatedCharacter(st, g, st->S(390), st->S(136), false, elapsed_s);
    } else {
      PaintAnimatedCharacter(st, g, st->S(342), st->S(156), false, elapsed_s);
    }

    if (is_modal) {
      BYTE dim_a = static_cast<BYTE>(168.0 * fade_t);
      Gdiplus::SolidBrush dim_br(Gdiplus::Color(dim_a, 6, 18, 32));
      g.FillRectangle(&dim_br, 0, 0, cw, ch);

      Gdiplus::RectF mrf(static_cast<float>(st->S(kModalLeft)),
                         static_cast<float>(st->S(kModalTop)),
                         static_cast<float>(st->S(kModalRight - kModalLeft)),
                         static_cast<float>(st->S(kModalBottom - kModalTop)));
      Gdiplus::GraphicsPath mp;
      AddRoundedRectPath(mp, mrf, static_cast<float>(st->S(12)));
      BYTE card_a = static_cast<BYTE>(236.0 * fade_t);
      Gdiplus::SolidBrush fill(FromColorRef(kColPanel, card_a));
      Gdiplus::Pen border(FromColorRef(kColStroke, 230), 1.0f);
      g.FillPath(&fill, &mp);
      g.DrawPath(&border, &mp);
    } else if (is_stage2) {
      Gdiplus::RectF crf(static_cast<float>(st->S(kS2Left)),
                         static_cast<float>(st->S(kS2Top)),
                         static_cast<float>(st->S(kS2Right - kS2Left)),
                         static_cast<float>(st->S(kS2Bottom - kS2Top)));
      Gdiplus::GraphicsPath cp;
      AddRoundedRectPath(cp, crf, static_cast<float>(st->S(12)));
      BYTE card_a = static_cast<BYTE>(228.0 * fade_t);
      Gdiplus::SolidBrush fill(FromColorRef(kColPanel, card_a));
      Gdiplus::Pen border(FromColorRef(kColStroke, 225), 1.0f);
      g.FillPath(&fill, &cp);
      g.DrawPath(&border, &cp);
    } else if (st->page == WizardPage::kStaging) {
      Gdiplus::RectF srf(static_cast<float>(st->S(140)), static_cast<float>(st->S(416)),
                         static_cast<float>(st->S(760)), static_cast<float>(st->S(216)));
      Gdiplus::GraphicsPath sp;
      AddRoundedRectPath(sp, srf, static_cast<float>(st->S(12)));
      Gdiplus::SolidBrush fill(FromColorRef(kColPanel, 224));
      Gdiplus::Pen border(FromColorRef(kColStroke, 220), 1.0f);
      g.FillPath(&fill, &sp);
      g.DrawPath(&border, &sp);
    }

    // Top status pill chrome
    Gdiplus::RectF pill_rf(static_cast<float>(st->S(144)), static_cast<float>(st->S(16)),
                           static_cast<float>(st->S(172)), static_cast<float>(st->S(24)));
    Gdiplus::GraphicsPath pp;
    AddRoundedRectPath(pp, pill_rf, static_cast<float>(st->S(12)));
    Gdiplus::SolidBrush pfill(FromColorRef(kColRaised, 200));
    Gdiplus::Pen ppen(FromColorRef(kColStroke, 200), 1.0f);
    g.FillPath(&pfill, &pp);
    g.DrawPath(&ppen, &pp);

    // Crisp 1px outer frame
    Gdiplus::Pen outer_pen(FromColorRef(kColStroke, 220), 1.0f);
    g.DrawRectangle(&outer_pen, 0, 0, cw - 1, ch - 1);
  }

  // 3. Draw dynamic text directly with GDI after Gdiplus::Graphics scope ends
  std::wstring pill_txt = st->opts.channel == "nightly" ? L"NIGHTLY" : L"STABLE";
  if (st->release.ok && !st->release.version.empty()) {
    pill_txt += L" · " + Utf8ToW(st->release.version);
  } else if (st->opts.installed_mode) {
    pill_txt += L" · INSTALLED";
  }
  ::SetBkMode(st->back_dc, TRANSPARENT);
  HGDIOBJ opf = ::SelectObject(st->back_dc, st->small_font);
  ::SetTextColor(st->back_dc, kColCyan);
  RECT prc = {st->S(144), st->S(16), st->S(316), st->S(40)};
  ::DrawTextW(st->back_dc, pill_txt.c_str(), -1, &prc, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
  ::SelectObject(st->back_dc, opf);

  if (st->page == WizardPage::kHero) {
    HGDIOBJ off = ::SelectObject(st->back_dc, st->micro_font);
    ::SetTextColor(st->back_dc, RGB(128, 150, 182));
    RECT frc = {st->S(420), ch - st->S(26), cw - st->S(16), ch - st->S(10)};
    ::DrawTextW(
        st->back_dc,
        L"Unprivileged per-user AI runtime · Win32 AppContainer isolated · HTTPS + SHA-256 verified",
        -1, &frc, DT_RIGHT | DT_BOTTOM | DT_SINGLELINE | DT_NOPREFIX);
    ::SelectObject(st->back_dc, off);
  }

  // 4. Single hardware-accelerated BitBlt to the window DC
  ::BitBlt(hdc, 0, 0, cw, ch, st->back_dc, 0, 0, SRCCOPY);
}

void DrawOwnerControl(WizardState* st, const DRAWITEMSTRUCT* dis) {
  if (dis == nullptr) return;
  int id = static_cast<int>(dis->CtlID);
  RECT rc = dis->rcItem;
  int w = rc.right - rc.left;
  int h = rc.bottom - rc.top;
  if (w <= 0 || h <= 0) return;

  HDC mem_dc = nullptr;
  HBITMAP mem_dib = nullptr;
  HGDIOBJ mem_old = nullptr;
  void* mem_bits = nullptr;
  if (!Create32bppDibDc(w, h, mem_dc, mem_dib, mem_old, mem_bits)) return;
  (void)mem_bits;
  auto cleanup_dc = [&]() {
    if (mem_old != nullptr) ::SelectObject(mem_dc, mem_old);
    if (mem_dib != nullptr) ::DeleteObject(mem_dib);
    ::DeleteDC(mem_dc);
  };

  COLORREF clear_col = kColPanel;
  if (id == kIdHeroQuickBtn || id == kIdHeroCustomBtn || id == kIdHeroLocateBtn ||
      IsHeroChannelBtnId(id) || IsTopChromeBtnId(id)) {
    clear_col = kColBackground;
  }

  if (id == kIdStageBar) {
    {
      Gdiplus::Graphics g(mem_dc);
      g.SetCompositingQuality(Gdiplus::CompositingQualityHighSpeed);
      g.SetSmoothingMode(Gdiplus::SmoothingModeAntiAlias);
      Gdiplus::SolidBrush clear_br(FromColorRef(clear_col));
      g.FillRectangle(&clear_br, 0, 0, w, h);

      Gdiplus::RectF track_rf(0.5f, 0.5f, static_cast<float>(w) - 1.0f,
                              static_cast<float>(h) - 1.0f);
      Gdiplus::GraphicsPath tp;
      AddRoundedRectPath(tp, track_rf, static_cast<float>(st->S(7)));
      Gdiplus::SolidBrush tfill(FromColorRef(kColRaised));
      Gdiplus::Pen tpen(FromColorRef(kColStroke), 1.0f);
      g.FillPath(&tfill, &tp);
      int pct = std::max(0, std::min(100, st->stage_percent));
      if (pct > 0) {
        float fill_w = (static_cast<float>(w) - 2.0f) * (static_cast<float>(pct) / 100.0f);
        if (fill_w < static_cast<float>(st->S(10))) fill_w = static_cast<float>(st->S(10));
        Gdiplus::RectF fill_rf(1.0f, 1.0f, fill_w, static_cast<float>(h) - 2.0f);
        Gdiplus::GraphicsPath fp;
        AddRoundedRectPath(fp, fill_rf, static_cast<float>(st->S(6)));
        Gdiplus::LinearGradientBrush bar_grad(
            Gdiplus::PointF(fill_rf.X, fill_rf.Y),
            Gdiplus::PointF(fill_rf.X + fill_rf.Width, fill_rf.Y),
            FromColorRef(kColBlue), FromColorRef(kColCyan));
        g.FillPath(&bar_grad, &fp);
      }
      g.DrawPath(&tpen, &tp);
    }
    ::BitBlt(dis->hDC, rc.left, rc.top, w, h, mem_dc, 0, 0, SRCCOPY);
    cleanup_dc();
    return;
  }

  bool disabled = (dis->itemState & ODS_DISABLED) != 0;
  bool pressed = (dis->itemState & ODS_SELECTED) != 0;
  bool focused = (dis->itemState & ODS_FOCUS) != 0;

  if (IsTopChromeBtnId(id)) {
    bool draw_glyph = !(id == kIdTopGearBtn && st->gear_bmp);
    {
      Gdiplus::Graphics g(mem_dc);
      g.SetCompositingQuality(Gdiplus::CompositingQualityHighSpeed);
      g.SetInterpolationMode(Gdiplus::InterpolationModeNearestNeighbor);
      g.SetSmoothingMode(Gdiplus::SmoothingModeAntiAlias);
      Gdiplus::SolidBrush clear_br(FromColorRef(clear_col));
      g.FillRectangle(&clear_br, 0, 0, w, h);

      Gdiplus::RectF trf(1.0f, 1.0f, static_cast<float>(w) - 2.0f,
                         static_cast<float>(h) - 2.0f);
      Gdiplus::GraphicsPath tp;
      AddRoundedRectPath(tp, trf, static_cast<float>(st->S(10)));
      COLORREF bg = (id == kIdTopCloseBtn && pressed)
                        ? RGB(165, 29, 42)
                        : (pressed ? RGB(24, 52, 90) : kColRaised);
      Gdiplus::SolidBrush tfill(FromColorRef(bg, 210));
      Gdiplus::Pen tpen(FromColorRef(focused ? kColCyan : kColStroke, 220), focused ? 2.0f : 1.0f);
      g.FillPath(&tfill, &tp);
      g.DrawPath(&tpen, &tp);
      if (id == kIdTopGearBtn && st->gear_bmp) {
        int pad = st->S(6);
        g.DrawImage(st->gear_bmp.get(), pad, pad);
      }
    }
    if (draw_glyph) {
      ::SetBkMode(mem_dc, TRANSPARENT);
      HGDIOBJ of = ::SelectObject(mem_dc, st->section_font);
      ::SetTextColor(mem_dc, kColText);
      RECT trc = {0, 0, w, h};
      ::DrawTextW(mem_dc, id == kIdTopMinBtn ? L"—" : L"×", -1, &trc,
                  DT_CENTER | DT_VCENTER | DT_SINGLELINE);
      ::SelectObject(mem_dc, of);
    }
    ::BitBlt(dis->hDC, rc.left, rc.top, w, h, mem_dc, 0, 0, SRCCOPY);
    cleanup_dc();
    return;
  }

  if (IsHeroChannelBtnId(id)) {
    bool active = (id == kIdHeroChanStable && st->opts.channel == "stable") ||
                  (id == kIdHeroChanNightly && st->opts.channel == "nightly");
    {
      Gdiplus::Graphics g(mem_dc);
      g.SetCompositingQuality(Gdiplus::CompositingQualityHighSpeed);
      g.SetSmoothingMode(Gdiplus::SmoothingModeAntiAlias);
      Gdiplus::SolidBrush clear_br(FromColorRef(clear_col));
      g.FillRectangle(&clear_br, 0, 0, w, h);

      Gdiplus::RectF prf(1.0f, 1.0f, static_cast<float>(w) - 2.0f,
                         static_cast<float>(h) - 2.0f);
      Gdiplus::GraphicsPath pp;
      AddRoundedRectPath(pp, prf, static_cast<float>(st->S(14)));
      COLORREF bg = pressed ? RGB(23, 52, 88) : (active ? kColRaised : kColPanel);
      COLORREF bd = (active || focused) ? kColCyan : kColStroke;
      Gdiplus::SolidBrush fill_br(FromColorRef(bg, active ? 235 : 195));
      Gdiplus::Pen border_pen(FromColorRef(bd, 225), (active || focused) ? 1.5f : 1.0f);
      g.FillPath(&fill_br, &pp);
      g.DrawPath(&border_pen, &pp);

      Gdiplus::SolidBrush dot_br(FromColorRef(active ? kColCyan : kColStroke));
      int dot_d = st->S(6);
      g.FillEllipse(&dot_br, st->S(14), (h - dot_d) / 2, dot_d, dot_d);
    }
    std::wstring label = GetControlText(dis->hwndItem);
    ::SetBkMode(mem_dc, TRANSPARENT);
    HGDIOBJ of = ::SelectObject(mem_dc, st->small_font);
    ::SetTextColor(mem_dc, active ? kColText : kColMuted);
    RECT trc = {st->S(14), 0, w - st->S(4), h};
    ::DrawTextW(mem_dc, label.c_str(), -1, &trc, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
    ::SelectObject(mem_dc, of);
    ::BitBlt(dis->hDC, rc.left, rc.top, w, h, mem_dc, 0, 0, SRCCOPY);
    cleanup_dc();
    return;
  }

  if (IsLinkButtonId(id)) {
    {
      Gdiplus::Graphics g(mem_dc);
      g.SetCompositingQuality(Gdiplus::CompositingQualityHighSpeed);
      Gdiplus::SolidBrush clear_br(FromColorRef(clear_col));
      g.FillRectangle(&clear_br, 0, 0, w, h);
      if (focused) {
        Gdiplus::Pen fpen(FromColorRef(kColCyan, 180), 1.0f);
        g.DrawRectangle(&fpen, 1, 1, w - 2, h - 2);
      }
    }
    std::wstring label = GetControlText(dis->hwndItem);
    ::SetBkMode(mem_dc, TRANSPARENT);
    HGDIOBJ of = ::SelectObject(mem_dc, st->small_font);
    ::SetTextColor(mem_dc, pressed ? kColText : kColCyan);
    RECT trc = {0, 0, w, h};
    ::DrawTextW(mem_dc, label.c_str(), -1, &trc, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
    ::SelectObject(mem_dc, of);
    ::BitBlt(dis->hDC, rc.left, rc.top, w, h, mem_dc, 0, 0, SRCCOPY);
    cleanup_dc();
    return;
  }

  bool primary = IsPrimaryButtonId(id);
  bool danger = IsDangerButtonId(id);
  COLORREF fill_col = kColRaised;
  COLORREF border_col = kColStroke;
  COLORREF text_col = kColText;

  if (disabled) {
    fill_col = RGB(20, 38, 66);
    border_col = RGB(30, 50, 76);
    text_col = RGB(100, 120, 150);
  } else if (primary) {
    fill_col = pressed ? kColIndigo : kColBlue;
    border_col = focused ? kColCyan : kColBlue;
    text_col = RGB(255, 255, 255);
  } else if (danger) {
    fill_col = pressed ? RGB(115, 16, 24) : RGB(147, 0, 10);
    border_col = focused ? kColErrorInk : RGB(195, 50, 58);
    text_col = kColErrorInk;
  } else {
    fill_col = pressed ? RGB(23, 52, 88) : kColRaised;
    border_col = focused ? kColCyan : kColStroke;
    text_col = kColText;
  }

  {
    Gdiplus::Graphics g(mem_dc);
    g.SetCompositingQuality(Gdiplus::CompositingQualityHighSpeed);
    g.SetSmoothingMode(Gdiplus::SmoothingModeAntiAlias);
    Gdiplus::SolidBrush clear_br(FromColorRef(clear_col));
    g.FillRectangle(&clear_br, 0, 0, w, h);

    Gdiplus::RectF brf(1.0f, 1.0f, static_cast<float>(w) - 2.0f,
                       static_cast<float>(h) - 2.0f);
    Gdiplus::GraphicsPath bp;
    AddRoundedRectPath(bp, brf, static_cast<float>(st->S(12)));
    if (primary && !disabled) {
      Gdiplus::LinearGradientBrush pgrad(
          Gdiplus::PointF(brf.X, brf.Y), Gdiplus::PointF(brf.X + brf.Width, brf.Y),
          FromColorRef(kColIndigo), FromColorRef(kColBlue));
      g.FillPath(&pgrad, &bp);
    } else {
      Gdiplus::SolidBrush fill_br(FromColorRef(fill_col));
      g.FillPath(&fill_br, &bp);
    }
    Gdiplus::Pen border_pen(FromColorRef(border_col), focused ? 2.0f : 1.0f);
    g.DrawPath(&border_pen, &bp);
  }

  std::wstring label = GetControlText(dis->hwndItem);
  ::SetBkMode(mem_dc, TRANSPARENT);
  HGDIOBJ of = ::SelectObject(mem_dc, primary ? st->section_font : st->ui_font);
  ::SetTextColor(mem_dc, text_col);
  RECT trc = {0, 0, w, h};
  ::DrawTextW(mem_dc, label.c_str(), -1, &trc, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
  ::SelectObject(mem_dc, of);
  ::BitBlt(dis->hDC, rc.left, rc.top, w, h, mem_dc, 0, 0, SRCCOPY);
  cleanup_dc();
}

void HandleCommand(WizardState* st, WPARAM wParam, LPARAM) {
  int id = LOWORD(wParam);
  int code = HIWORD(wParam);

  if (id == kIdTopCloseBtn || id == kIdCancel) {
    ::DestroyWindow(st->hwnd);
    return;
  }
  if (id == kIdTopMinBtn) {
    ::ShowWindow(st->hwnd, SW_MINIMIZE);
    return;
  }
  if (id == kIdTopGearBtn) {
    if (st->page == WizardPage::kSettingsModal) {
      SwitchPage(st, st->return_page);
    } else {
      st->return_page = st->page;
      st->settings_tab = 0;
      SwitchPage(st, WizardPage::kSettingsModal);
    }
    return;
  }
  if (id == kIdCustomCloseBtn || id == kIdSetCloseBtn) {
    SwitchPage(st, st->return_page);
    return;
  }

  // Stage 1 Hero
  if (id == kIdHeroChanStable || id == kIdHeroChanNightly) {
    st->opts.channel = (id == kIdHeroChanNightly) ? "nightly" : "stable";
    st->release = ResolvedRelease{};
    if (HWND b = ::GetDlgItem(st->hwnd, kIdHeroChanStable)) ::InvalidateRect(b, nullptr, FALSE);
    if (HWND b = ::GetDlgItem(st->hwnd, kIdHeroChanNightly)) ::InvalidateRect(b, nullptr, FALSE);
    ::InvalidateRect(st->hwnd, nullptr, FALSE);
    return;
  }
  if (id == kIdHeroQuickBtn) {
    st->quick_setup_flow = true;
    st->stage_status_text = "Running preflight & Win32 AppContainer probe...";
    st->stage_log_text = "Running host preflight and Step A AppContainer probe...\r\n";
    SwitchPage(st, WizardPage::kStaging);
    StartAsyncPreflight(st);
    return;
  }
  if (id == kIdHeroCustomBtn) {
    st->return_page = WizardPage::kHero;
    SwitchPage(st, WizardPage::kCustomInstallModal);
    if (!st->release.ok && !st->busy) StartAsyncResolveRelease(st);
    return;
  }
  if (id == kIdHeroLocateBtn || id == kIdLocateExistingBtn) {
    std::wstring picked = BrowseForFolder(st->hwnd, L"Select existing Kinaiya install directory (containing layout.json)");
    if (!picked.empty()) {
      std::vector<uint8_t> bytes;
      if (kinaiya::win::ReadOwnerOnlyBytes(picked + L"\\layout.json", 65536, bytes) ==
          kinaiya::win::ReadFileStatus::kOk) {
        JsonParseResult lp = ParseStrictJson(
            std::string_view(reinterpret_cast<const char*>(bytes.data()), bytes.size()),
            65536);
        if (lp.ok && lp.value.is_object()) {
          st->opts.layout.install = Utf8ToW(lp.value.GetString("install"));
          st->opts.layout.data = Utf8ToW(lp.value.GetString("data"));
          st->opts.layout.config = Utf8ToW(lp.value.GetString("config"));
          st->opts.layout.workspace = Utf8ToW(lp.value.GetString("workspace"));
          st->opts.layout.cache = Utf8ToW(lp.value.GetString("cache"));
          st->opts.layout.bin = Utf8ToW(lp.value.GetString("bin"));
          st->opts.installed_mode = true;
          LoadDefaultsIntoState(st);
          st->return_page = WizardPage::kHero;
          SwitchPage(st, WizardPage::kSettingsModal);
          return;
        }
      }
      ::MessageBoxW(st->hwnd, L"Selected folder does not contain a valid owner-only layout.json.",
                    L"Locate Installation", MB_OK | MB_ICONWARNING);
    }
    return;
  }

  // Custom Installation Modal
  if (id == kIdCustomInstallGoBtn) {
    SaveCurrentPageInputs(st);
    uint64_t free_b = 0;
    std::string err;
    if (!ValidateDisjointLayout(st->opts.layout, free_b, err)) {
      ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Invalid Layout",
                    MB_OK | MB_ICONWARNING);
      return;
    }
    if (!st->release.ok) {
      ::MessageBoxW(st->hwnd,
                    L"Please click 'Check Release' to verify an official release first.",
                    L"Release Required", MB_OK | MB_ICONWARNING);
      return;
    }
    st->quick_setup_flow = true;
    SwitchPage(st, WizardPage::kStaging);
    if (!st->preflight.ok) {
      StartAsyncPreflight(st);
    } else {
      StartAsyncStaging(st);
    }
    return;
  }
  if (id == kIdStageContinueBtn) {
    st->opts.installed_mode = true;
    if (!st->preflight.ok) {
      SwitchPage(st, WizardPage::kCardPreflight);
      StartAsyncPreflight(st);
    } else {
      SwitchPage(st, WizardPage::kCardPreflight);
    }
    return;
  }
  if (id == kIdStageFinishBtn) {
    std::string err;
    if (!LaunchInstalledDesktop(st->opts.layout, true, err)) {
      ::MessageBoxW(st->hwnd,
                    L"Desktop client is staged; continuing to Guided Setup to configure your provider.",
                    L"Setup Guidance", MB_OK | MB_ICONINFORMATION);
      SwitchPage(st, WizardPage::kCardSubsystems);
      return;
    }
    ::DestroyWindow(st->hwnd);
    return;
  }

  // Stage 2 Back / Continue
  if (id == kIdBack) {
    SaveCurrentPageInputs(st);
    if (st->page == WizardPage::kCardSubsystems) {
      SwitchPage(st, WizardPage::kCardPreflight);
    } else if (st->page == WizardPage::kCardVoicePipeline) {
      SwitchPage(st, WizardPage::kCardSubsystems);
    } else if (st->page == WizardPage::kCardProviders) {
      SwitchPage(st, st->topo_converse ? WizardPage::kCardVoicePipeline : WizardPage::kCardSubsystems);
    } else if (st->page == WizardPage::kCardPairingAndFinish) {
      if (st->topo_agent || st->topo_converse || st->topo_decisions) {
        SwitchPage(st, WizardPage::kCardProviders);
      } else {
        SwitchPage(st, WizardPage::kCardSubsystems);
      }
    }
    return;
  }
  if (id == kIdNext) {
    SaveCurrentPageInputs(st);
    if (st->page == WizardPage::kCardPreflight) {
      SwitchPage(st, WizardPage::kCardSubsystems);
    } else if (st->page == WizardPage::kCardSubsystems) {
      if (st->topo_converse) {
        SwitchPage(st, WizardPage::kCardVoicePipeline);
      } else if (st->topo_agent || st->topo_decisions) {
        st->prov_tab = st->topo_agent ? 0 : 2;
        SwitchPage(st, WizardPage::kCardProviders);
      } else {
        SwitchPage(st, WizardPage::kCardPairingAndFinish);
      }
    } else if (st->page == WizardPage::kCardVoicePipeline) {
      if (st->topo_agent || st->topo_converse || st->topo_decisions) {
        st->prov_tab = st->topo_agent ? 0 : (st->topo_converse ? 1 : 2);
        SwitchPage(st, WizardPage::kCardProviders);
      } else {
        SwitchPage(st, WizardPage::kCardPairingAndFinish);
      }
    } else if (st->page == WizardPage::kCardProviders) {
      SwitchPage(st, WizardPage::kCardPairingAndFinish);
    }
    return;
  }

  // Preflight helpers
  if (id == kIdRecheckBtn) {
    StartAsyncPreflight(st);
    BuildPage(st, false);
    return;
  }
  if (id == kIdPythonOrgBtn) {
    ::ShellExecuteW(st->hwnd, L"open", L"https://www.python.org/downloads/windows/",
                    nullptr, nullptr, SW_SHOWNORMAL);
    return;
  }
  if (id == kIdBrowsePythonBtn) {
    std::wstring py = BrowseForPythonExe(st->hwnd);
    if (!py.empty()) {
      st->opts.explicit_python = py;
      StartAsyncPreflight(st);
      BuildPage(st, false);
    }
    return;
  }
  if (id == kIdChanStable || id == kIdChanNightly) {
    SaveCurrentPageInputs(st);
    st->opts.channel = (id == kIdChanNightly) ? "nightly" : "stable";
    st->release = ResolvedRelease{};
    StartAsyncResolveRelease(st);
    BuildPage(st, false);
    return;
  }
  if (id == kIdResolveBtn) {
    SaveCurrentPageInputs(st);
    StartAsyncResolveRelease(st);
    BuildPage(st, false);
    return;
  }
  if (id == kIdBrowseBundle) {
    SaveCurrentPageInputs(st);
    std::wstring picked = BrowseForFolder(st->hwnd, L"Select Verified Offline Release Bundle Folder");
    if (!picked.empty()) {
      st->opts.bundle_dir = picked;
      st->release = ResolvedRelease{};
      StartAsyncResolveRelease(st);
      BuildPage(st, false);
    }
    return;
  }
  if (id == kIdClearBundle) {
    SaveCurrentPageInputs(st);
    st->opts.bundle_dir.clear();
    st->release = ResolvedRelease{};
    StartAsyncResolveRelease(st);
    BuildPage(st, false);
    return;
  }
  if (id == kIdBrowseInstall || id == kIdBrowseData || id == kIdBrowseWorkspace) {
    std::wstring picked = BrowseForFolder(st->hwnd, L"Select Kinaiya Folder");
    if (!picked.empty()) {
      int target_id = (id == kIdBrowseInstall)
                          ? kIdEditInstall
                          : (id == kIdBrowseData ? kIdEditData : kIdEditWorkspace);
      ::SetWindowTextW(::GetDlgItem(st->hwnd, target_id), picked.c_str());
      if (id == kIdBrowseInstall) {
        ::SetWindowTextW(::GetDlgItem(st->hwnd, kIdCustomDiskLabel),
                         FormatFreeDiskLabel(picked).c_str());
      }
    }
    return;
  }
  if (id == kIdTopoAdvancedToggle) {
    SaveCurrentPageInputs(st);
    st->show_advanced_topo = !st->show_advanced_topo;
    BuildPage(st, false);
    return;
  }

  // Provider tabs & presets
  if (id == kIdProvTabAgent || id == kIdProvTabConverse || id == kIdProvTabDecisions) {
    SaveCurrentPageInputs(st);
    st->prov_tab = (id == kIdProvTabAgent) ? 0 : (id == kIdProvTabConverse ? 1 : 2);
    BuildPage(st, false);
    return;
  }
  if (id == kIdAgentPreset && code == CBN_SELCHANGE) {
    LRESULT sel = ::SendMessageW(::GetDlgItem(st->hwnd, kIdAgentPreset), CB_GETCURSEL, 0, 0);
    if (sel == 0) {
      st->agent_adapter = "lmstudio";
      st->agent_endpoint = "http://127.0.0.1:1234/v1";
      st->agent_allow_cloud = false;
      st->agent_cred_mode = "none";
      if (!st->agent_secret_or_env.empty()) {
        ::SecureZeroMemory(st->agent_secret_or_env.data(), st->agent_secret_or_env.size());
        st->agent_secret_or_env.clear();
      }
      st->agent_reasoning = "none";
    } else if (sel == 1) {
      st->agent_adapter = "meta";
      st->agent_endpoint = "https://api.muse.kinaiya.io/v1";
      st->agent_allow_cloud = true;
      if (st->agent_cred_mode == "none") st->agent_cred_mode = "save_env";
    } else if (sel == 2) {
      st->agent_adapter = "meta";
      st->agent_endpoint = "https://openrouter.ai/api/v1";
      st->agent_allow_cloud = true;
      if (st->agent_cred_mode == "none") st->agent_cred_mode = "save_env";
    } else if (sel == 3) {
      st->agent_adapter = "meta";
      st->agent_endpoint = "https://";
      st->agent_allow_cloud = true;
      if (st->agent_cred_mode == "none") st->agent_cred_mode = "save_env";
    }
    BuildPage(st, false);
    return;
  }
  if (id == kIdAgentAdapter && code == CBN_SELCHANGE) {
    SaveCurrentPageInputs(st);
    if (st->agent_adapter == "lmstudio") {
      st->agent_allow_cloud = false;
      st->agent_cred_mode = "none";
      if (!st->agent_secret_or_env.empty()) {
        ::SecureZeroMemory(st->agent_secret_or_env.data(), st->agent_secret_or_env.size());
        st->agent_secret_or_env.clear();
      }
      st->agent_reasoning = "none";
    } else if (st->agent_cred_mode == "none") {
      st->agent_cred_mode = "save_env";
    }
    BuildPage(st, false);
    return;
  }
  if (id == kIdAgentDiscoverBtn || id == kIdConvDiscoverBtn || id == kIdDecDiscoverBtn) {
    SaveCurrentPageInputs(st);
    std::string pid = (id == kIdAgentDiscoverBtn) ? "p01" : (id == kIdConvDiscoverBtn ? "p02" : "p03");
    std::string ep = (id == kIdAgentDiscoverBtn) ? st->agent_endpoint : (id == kIdConvDiscoverBtn ? st->conv_endpoint : st->dec_endpoint);
    std::string ad = (id == kIdAgentDiscoverBtn) ? st->agent_adapter : (id == kIdConvDiscoverBtn ? st->conv_adapter : st->dec_adapter);
    bool ac = (id == kIdAgentDiscoverBtn) ? st->agent_allow_cloud : (id == kIdConvDiscoverBtn ? st->conv_allow_cloud : st->dec_allow_cloud);
    std::string cm = (id == kIdAgentDiscoverBtn) ? st->agent_cred_mode : (id == kIdConvDiscoverBtn ? st->conv_cred_mode : st->dec_cred_mode);
    std::string sec = (id == kIdAgentDiscoverBtn) ? st->agent_secret_or_env : (id == kIdConvDiscoverBtn ? st->conv_secret : st->dec_secret);

    if (!IsLocalEndpointStr(ep) && !ac) {
      ::MessageBoxW(st->hwnd,
                    L"Remote model discovery requires checking Cloud Disclosure consent first.",
                    L"Cloud Disclosure Required", MB_OK | MB_ICONWARNING);
      return;
    }
    JsonValue req = JsonValue::MakeObject();
    req.Set("profile_id", JsonValue::String(pid));
    req.Set("name", JsonValue::String(pid));
    req.Set("base_url", JsonValue::String(ep));
    req.Set("adapter_kind", JsonValue::String(ad));
    req.Set("allow_cloud", JsonValue::Bool(ac));
    if (cm == "env_ref" && !sec.empty()) {
      req.Set("credential_env", JsonValue::String(sec));
    } else if (!sec.empty()) {
      req.Set("api_key", JsonValue::String(sec));
    }
    JsonValue resp;
    std::string err;
    if (!BridgeDiscoverModels(st->opts.layout, std::move(req), resp, err)) {
      ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Model Discovery",
                    MB_OK | MB_ICONWARNING);
      return;
    }
    std::vector<std::string> found;
    const JsonValue* arr = resp.Find("models");
    if (arr != nullptr && arr->is_array()) {
      for (const auto& m : arr->as_array()) {
        if (m.is_string()) found.push_back(m.as_string());
      }
    }
    if (id == kIdAgentDiscoverBtn) {
      st->discovered_models = std::move(found);
      if (!st->discovered_models.empty()) st->agent_model = st->discovered_models.front();
    } else if (id == kIdConvDiscoverBtn) {
      st->conv_discovered_models = std::move(found);
      if (!st->conv_discovered_models.empty()) st->conv_model = st->conv_discovered_models.front();
    } else {
      st->dec_discovered_models = std::move(found);
      if (!st->dec_discovered_models.empty()) st->dec_model = st->dec_discovered_models.front();
    }
    BuildPage(st, false);
    return;
  }

  // Card 5: Phone Pairing + Test + Save & Launch
  if (id == kIdPairGenerateBtn) {
    SaveCurrentPageInputs(st);
    std::string err;
    if (!st->config_committed) {
      JsonValue cresp;
      if (!BridgeCommitSetup(st->opts.layout, BuildCommitPayload(st), cresp, err)) {
        ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Save Required Before Pairing",
                      MB_OK | MB_ICONWARNING);
        return;
      }
      st->config_committed = true;
    }
    JsonValue presp;
    if (!BridgeIssuePairing(st->opts.layout, presp, err)) {
      ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Pairing Code Failed",
                    MB_OK | MB_ICONWARNING);
      return;
    }
    st->pairing_code = presp.GetString("pairing_code");
    std::string surl = presp.GetString("session_url");
    if (!surl.empty()) st->pairing_session_url = surl;
    st->pairing_skip = false;
    BuildPage(st, false);
    return;
  }
  if (id == kIdPairCopyBtn) {
    CopyTextToClipboard(st->hwnd, Utf8ToW(st->pairing_code));
    return;
  }
  if (id == kIdProbeMetaBtn || id == kIdProbeInfBtn) {
    bool inf = (id == kIdProbeInfBtn);
    if (inf) {
      int rc = ::MessageBoxW(
          st->hwnd,
          L"Run a minimal 1-token inference probe? Remote cloud providers may incur API cost.",
          L"Confirm Inference Probe", MB_YESNO | MB_ICONWARNING);
      if (rc != IDYES) return;
    }
    JsonValue req = JsonValue::MakeObject();
    req.Set("endpoint", JsonValue::String(st->agent_endpoint));
    req.Set("model", JsonValue::String(st->agent_model));
    req.Set("role", JsonValue::String("agent"));
    req.Set("adapter_kind", JsonValue::String(st->agent_adapter));
    req.Set("allow_cloud", JsonValue::Bool(st->agent_allow_cloud));
    req.Set("profile_id", JsonValue::String("p01"));
    req.Set("run_inference_probe", JsonValue::Bool(inf));
    if (st->agent_cred_mode == "env_ref" && !st->agent_secret_or_env.empty()) {
      req.Set("credential_env", JsonValue::String(st->agent_secret_or_env));
    } else if (!st->agent_secret_or_env.empty()) {
      req.Set("api_key", JsonValue::String(st->agent_secret_or_env));
    }
    JsonValue resp;
    std::string err;
    if (!BridgeProbeConnection(st->opts.layout, std::move(req), resp, err)) {
      st->probe_status_text = "Probe failed: " + err;
    } else {
      const JsonValue* probe = resp.Find("probe");
      if (probe != nullptr && probe->is_object()) {
        st->probe_status_text = "Readiness: " + probe->GetString("overall_readiness") +
                                " — " + probe->GetString("message");
      }
    }
    BuildPage(st, false);
    return;
  }
  if (id == kIdSaveAndLaunchBtn) {
    SaveCurrentPageInputs(st);
    JsonValue resp;
    std::string err;
    if (!BridgeCommitSetup(st->opts.layout, BuildCommitPayload(st), resp, err)) {
      ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Save Configuration Failed",
                    MB_OK | MB_ICONERROR);
      return;
    }
    st->config_committed = true;
    if (!LaunchInstalledDesktop(st->opts.layout, true, err)) {
      ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Launch Failed",
                    MB_OK | MB_ICONERROR);
      return;
    }
    ::DestroyWindow(st->hwnd);
    return;
  }

  // Settings & Maintenance Modal
  if (id == kIdSetTabInfo || id == kIdSetTabMaint) {
    st->settings_tab = (id == kIdSetTabInfo) ? 0 : 1;
    BuildPage(st, false);
    return;
  }
  if (id == kIdMaintLaunchBtn) {
    std::string err;
    if (!LaunchInstalledDesktop(st->opts.layout, false, err)) {
      ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Launch Failed",
                    MB_OK | MB_ICONERROR);
      return;
    }
    ::DestroyWindow(st->hwnd);
    return;
  }
  if (id == kIdMaintWizardBtn) {
    st->opts.installed_mode = true;
    SwitchPage(st, WizardPage::kCardSubsystems);
    return;
  }
  if (id == kIdMaintDoctorBtn) {
    JsonValue resp;
    std::string err;
    if (BridgeDoctor(st->opts.layout, true, resp, err)) {
      st->maint_output_text = resp.Dump(2);
    } else {
      st->maint_output_text = "Doctor failed: " + err;
    }
    BuildPage(st, false);
    return;
  }
  if (id == kIdMaintRecoverBtn) {
    JsonValue resp;
    std::string err;
    if (BridgeRecover(st->opts.layout, st->opts.explicit_python, resp, err)) {
      st->maint_output_text = resp.Dump(2);
    } else {
      st->maint_output_text = "Recover failed: " + err;
    }
    BuildPage(st, false);
    return;
  }
  if (id == kIdMaintLogBtn) {
    st->maint_output_text = ReadTailTextFile(st->opts.layout.cache + L"\\install.log", 65536);
    BuildPage(st, false);
    return;
  }
  if (id == kIdMaintRollbackBtn) {
    std::string gen = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdMaintRollbackEdit)));
    JsonValue resp;
    std::string err;
    if (BridgeRollback(st->opts.layout, st->opts.explicit_python, gen, resp, err)) {
      st->maint_output_text = resp.Dump(2);
    } else {
      st->maint_output_text = "Rollback failed: " + err;
    }
    BuildPage(st, false);
    return;
  }
  if (id == kIdMaintUpdateBtn) {
    st->maint_update_flow = true;
    st->return_page = WizardPage::kSettingsModal;
    SwitchPage(st, WizardPage::kCustomInstallModal);
    StartAsyncPreflight(st);
    StartAsyncResolveRelease(st);
    return;
  }
  if (id == kIdMaintUninstallBtn) {
    st->return_page = WizardPage::kSettingsModal;
    SwitchPage(st, WizardPage::kUninstallConfirm);
    return;
  }
  if (id == kIdUninstExecuteBtn) {
    bool del_data =
        (::SendMessageW(::GetDlgItem(st->hwnd, kIdUninstDeleteDataChk), BM_GETCHECK, 0, 0) ==
         BST_CHECKED);
    std::string conf = WToUtf8(GetControlText(::GetDlgItem(st->hwnd, kIdUninstConfirmEdit)));
    if (del_data && conf != "DELETE") {
      ::MessageBoxW(st->hwnd,
                    L"To delete private data, type DELETE in the confirmation box.",
                    L"Confirmation Required", MB_OK | MB_ICONWARNING);
      return;
    }
    if (!st->opts.self_exe.empty() &&
        IsExeInsideDirectory(st->opts.self_exe, st->opts.layout.install)) {
      std::vector<std::wstring> args = {L"--uninstall-ui",
                                        L"--install-dir", st->opts.layout.install,
                                        L"--data-dir", st->opts.layout.data,
                                        L"--workspace", st->opts.layout.workspace};
      if (del_data) {
        args.push_back(L"--delete-data");
        args.push_back(L"--confirm-data-deletion");
        args.push_back(L"DELETE");
      }
      std::string err;
      if (!LaunchTempMaintenanceSelf(st->opts.self_exe, args, err)) {
        ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Uninstall Failed",
                      MB_OK | MB_ICONERROR);
        return;
      }
      ::DestroyWindow(st->hwnd);
      return;
    }
    JsonValue resp;
    std::string err;
    if (!BridgeUninstall(st->opts.layout, st->opts.explicit_python, del_data,
                         conf, resp, err)) {
      ::MessageBoxW(st->hwnd, Utf8ToW(err).c_str(), L"Uninstall Failed",
                    MB_OK | MB_ICONERROR);
      return;
    }
    ::MessageBoxW(st->hwnd,
                  L"Kinaiya has been uninstalled. Your Workspace folder was preserved.",
                  L"Uninstall Complete", MB_OK | MB_ICONINFORMATION);
    ::DestroyWindow(st->hwnd);
    return;
  }
}

LRESULT CALLBACK WizardWndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
  auto* st = reinterpret_cast<WizardState*>(::GetWindowLongPtrW(hwnd, GWLP_USERDATA));
  switch (msg) {
    case WM_CREATE: {
      auto* cs = reinterpret_cast<CREATESTRUCTW*>(lParam);
      st = reinterpret_cast<WizardState*>(cs->lpCreateParams);
      st->hwnd = hwnd;
      ::SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(st));
      st->dpi = ::GetDpiForWindow(hwnd);
      st->anim_start_ms = ::GetTickCount64();
      st->page_enter_ms = st->anim_start_ms;

      BOOL anim = TRUE;
      if (::SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, &anim, 0)) {
        st->anim_enabled = (anim != FALSE);
      }

      // Rounded borderless window corners on Windows 11
      DWORD round_pref = 2;  // DWMWCP_ROUND
      ::DwmSetWindowAttribute(hwnd, 33 /*DWMWA_WINDOW_CORNER_PREFERENCE*/,
                              &round_pref, sizeof(round_pref));

      LoadEmbeddedResources(st);
      st->br_bg = ::CreateSolidBrush(kColBackground);
      st->br_panel = ::CreateSolidBrush(kColPanel);
      st->br_raised = ::CreateSolidBrush(kColRaised);

      const wchar_t* inter = L"Inter";
      st->hero_font = ::CreateFontW(
          -st->S(26), 0, 0, 0, FW_BOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
          OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
          DEFAULT_PITCH | FF_DONTCARE, inter);
      st->title_font = ::CreateFontW(
          -st->S(21), 0, 0, 0, FW_BOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
          OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
          DEFAULT_PITCH | FF_DONTCARE, inter);
      st->section_font = ::CreateFontW(
          -st->S(15), 0, 0, 0, FW_SEMIBOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
          OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
          DEFAULT_PITCH | FF_DONTCARE, inter);
      st->ui_font = ::CreateFontW(
          -st->S(14), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
          OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
          DEFAULT_PITCH | FF_DONTCARE, inter);
      st->small_font = ::CreateFontW(
          -st->S(13), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
          OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
          DEFAULT_PITCH | FF_DONTCARE, inter);
      st->micro_font = ::CreateFontW(
          -std::max(10, st->S(8)), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE,
          DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
          CLEARTYPE_QUALITY, DEFAULT_PITCH | FF_DONTCARE, inter);
      st->mono_font = ::CreateFontW(
          -st->S(13), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
          OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
          FIXED_PITCH | FF_MODERN, L"Consolas");
      st->code_font = ::CreateFontW(
          -st->S(20), 0, 0, 0, FW_BOLD, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
          OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
          FIXED_PITCH | FF_MODERN, L"Consolas");

      EnsureStaticBackgroundCache(st, st->S(kWinW), st->S(kWinH));

      // Top-right floating translucent chrome buttons
      st->top_gear_btn = ::CreateWindowExW(
          0, L"BUTTON", L"", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW,
          st->S(910), st->S(12), st->S(34), st->S(34), hwnd,
          reinterpret_cast<HMENU>(static_cast<INT_PTR>(kIdTopGearBtn)), st->hInstance, nullptr);
      st->top_min_btn = ::CreateWindowExW(
          0, L"BUTTON", L"—", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW,
          st->S(950), st->S(12), st->S(34), st->S(34), hwnd,
          reinterpret_cast<HMENU>(static_cast<INT_PTR>(kIdTopMinBtn)), st->hInstance, nullptr);
      st->top_close_btn = ::CreateWindowExW(
          0, L"BUTTON", L"×", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW,
          st->S(990), st->S(12), st->S(34), st->S(34), hwnd,
          reinterpret_cast<HMENU>(static_cast<INT_PTR>(kIdTopCloseBtn)), st->hInstance, nullptr);

      // Stage 2 card navigation footer buttons
      st->btn_back = ::CreateWindowExW(
          0, L"BUTTON", L"< Back", WS_CHILD | WS_TABSTOP | BS_OWNERDRAW,
          st->S(kS2X), st->S(574), st->S(105), st->S(36), hwnd,
          reinterpret_cast<HMENU>(static_cast<INT_PTR>(kIdBack)), st->hInstance, nullptr);
      st->btn_next = ::CreateWindowExW(
          0, L"BUTTON", L"Continue >", WS_CHILD | WS_TABSTOP | BS_OWNERDRAW,
          st->S(kS2X + 465), st->S(574), st->S(145), st->S(36), hwnd,
          reinterpret_cast<HMENU>(static_cast<INT_PTR>(kIdNext)), st->hInstance, nullptr);
      st->btn_cancel = ::CreateWindowExW(
          0, L"BUTTON", L"Close", WS_CHILD | WS_TABSTOP | BS_OWNERDRAW,
          st->S(kS2X + 115), st->S(574), st->S(95), st->S(36), hwnd,
          reinterpret_cast<HMENU>(static_cast<INT_PTR>(kIdCancel)), st->hInstance, nullptr);

      for (HWND b : {st->btn_back, st->btn_next, st->btn_cancel}) {
        ::SendMessageW(b, WM_SETFONT, reinterpret_cast<WPARAM>(st->ui_font), TRUE);
      }

      if (st->opts.installed_mode) {
        LoadDefaultsIntoState(st);
      }

      if (st->opts.uninstall_ui) {
        st->return_page = WizardPage::kSettingsModal;
        st->page = WizardPage::kUninstallConfirm;
      } else if (st->opts.installed_mode && !st->opts.reconfigure_section.empty()) {
        if (st->opts.reconfigure_section == "model") {
          st->prov_tab = 0;
          st->page = WizardPage::kCardProviders;
        } else if (st->opts.reconfigure_section == "converse") {
          st->topo_converse = true;
          st->topo_decisions = true;
          st->prov_tab = 1;
          st->page = WizardPage::kCardProviders;
        } else {
          st->page = WizardPage::kCardSubsystems;
        }
      } else if (st->opts.installed_mode && !st->opts.force_wizard) {
        st->return_page = WizardPage::kHero;
        st->page = WizardPage::kSettingsModal;
      } else if (st->opts.installed_mode && st->opts.force_wizard) {
        st->page = WizardPage::kCardSubsystems;
      } else {
        st->page = WizardPage::kHero;
      }
      BuildPage(st, true);

      if (st->anim_enabled) {
        ::SetTimer(hwnd, kAnimTimerId, 16, nullptr);
      }
      return 0;
    }
    case WM_NCHITTEST: {
      LRESULT hit = ::DefWindowProcW(hwnd, msg, wParam, lParam);
      if (hit == HTCLIENT && st != nullptr) {
        POINT pt{static_cast<short>(LOWORD(lParam)), static_cast<short>(HIWORD(lParam))};
        ::ScreenToClient(hwnd, &pt);
        if (pt.y >= 0 && pt.y < st->S(kTopBarH)) {
          auto over_btn = [&](HWND b) {
            if (b == nullptr || !::IsWindowVisible(b)) return false;
            RECT br{};
            ::GetWindowRect(b, &br);
            POINT scr{static_cast<short>(LOWORD(lParam)), static_cast<short>(HIWORD(lParam))};
            return ::PtInRect(&br, scr) != FALSE;
          };
          if (!over_btn(st->top_gear_btn) && !over_btn(st->top_min_btn) &&
              !over_btn(st->top_close_btn)) {
            return HTCAPTION;
          }
        }
      }
      return hit;
    }
    case WM_TIMER:
      if (wParam == kAnimTimerId && st != nullptr) {
        ::InvalidateRect(hwnd, nullptr, FALSE);
      }
      return 0;
    case WM_ERASEBKGND:
      return 1;
    case WM_PAINT: {
      PAINTSTRUCT ps{};
      HDC hdc = ::BeginPaint(hwnd, &ps);
      if (st != nullptr) {
        PaintMoonlitWindow(st, hdc);
      }
      ::EndPaint(hwnd, &ps);
      return 0;
    }
    case WM_DRAWITEM:
      if (st != nullptr) {
        DrawOwnerControl(st, reinterpret_cast<const DRAWITEMSTRUCT*>(lParam));
      }
      return TRUE;
    case WM_CTLCOLORSTATIC: {
      if (st == nullptr) break;
      HDC hdc = reinterpret_cast<HDC>(wParam);
      HWND ctrl = reinterpret_cast<HWND>(lParam);
      int cid = ::GetDlgCtrlID(ctrl);
      wchar_t cls[32]{};
      ::GetClassNameW(ctrl, cls, 32);
      if (::_wcsicmp(cls, L"EDIT") == 0) {
        ::SetTextColor(hdc, kColText);
        ::SetBkColor(hdc, kColRaised);
        return reinterpret_cast<LRESULT>(st->br_raised);
      }
      bool is_muted = std::find(st->muted_static_ids.begin(),
                                st->muted_static_ids.end(), cid) !=
                      st->muted_static_ids.end();
      ::SetTextColor(hdc, (cid == kIdRecBadge) ? kColGreen : (is_muted ? kColMuted : kColText));
      ::SetBkColor(hdc, kColPanel);
      return reinterpret_cast<LRESULT>(st->br_panel);
    }
    case WM_CTLCOLOREDIT:
    case WM_CTLCOLORLISTBOX: {
      if (st == nullptr) break;
      HDC hdc = reinterpret_cast<HDC>(wParam);
      ::SetTextColor(hdc, kColText);
      ::SetBkColor(hdc, kColRaised);
      return reinterpret_cast<LRESULT>(st->br_raised);
    }
    case WM_COMMAND:
      if (st != nullptr) HandleCommand(st, wParam, lParam);
      return 0;
    case WM_APP_PREFLIGHT_DONE: {
      std::unique_ptr<PreflightReport> rep(reinterpret_cast<PreflightReport*>(lParam));
      if (st != nullptr && rep) {
        st->busy = false;
        st->preflight = std::move(*rep);
        if (st->quick_setup_flow) {
          if (!st->preflight.ok) {
            st->quick_setup_flow = false;
            ::MessageBoxW(st->hwnd, Utf8ToW(st->preflight.error).c_str(),
                          L"Preflight Check Failed", MB_OK | MB_ICONWARNING);
            SwitchPage(st, WizardPage::kCardPreflight);
          } else if (st->release.ok) {
            StartAsyncStaging(st);
          } else {
            st->stage_status_text = st->opts.bundle_dir.empty()
                                        ? "Resolving official Kinaiya release manifest..."
                                        : "Verifying offline release bundle manifest...";
            st->stage_log_text += "Preflight & Step A AppContainer probe passed.\r\n" +
                                  st->stage_status_text + "\r\n";
            if (HWND lbl = ::GetDlgItem(st->hwnd, kIdStageStatus)) {
              ::SetWindowTextW(lbl, Utf8ToW(st->stage_status_text).c_str());
            }
            if (HWND log = ::GetDlgItem(st->hwnd, kIdStageLog)) {
              ::SetWindowTextW(log, Utf8ToW(st->stage_log_text).c_str());
            }
            StartAsyncResolveRelease(st);
          }
        } else if (st->page == WizardPage::kCardPreflight) {
          BuildPage(st, false);
        }
      }
      return 0;
    }
    case WM_APP_RELEASE_DONE: {
      std::unique_ptr<ResolvedRelease> rel(reinterpret_cast<ResolvedRelease*>(lParam));
      if (st != nullptr && rel) {
        st->busy = false;
        st->release = std::move(*rel);
        if (st->quick_setup_flow) {
          st->quick_setup_flow = false;
          if (!st->release.ok) {
            std::wstring err_msg = Utf8ToW(st->release.error);
            if (st->opts.channel == "stable" && st->opts.bundle_dir.empty()) {
              err_msg += L"\r\n\r\nTip: Switch to Nightly on the welcome screen or choose an Offline Bundle in Custom Installation.";
            }
            ::MessageBoxW(st->hwnd, err_msg.c_str(),
                          L"Release Unavailable", MB_OK | MB_ICONWARNING);
            SwitchPage(st, WizardPage::kCustomInstallModal);
          } else {
            StartAsyncStaging(st);
          }
        } else if (st->page == WizardPage::kCustomInstallModal) {
          BuildPage(st, false);
        }
      }
      return 0;
    }
    case WM_APP_STAGE_PROGRESS: {
      std::unique_ptr<StageProgressInfo> info(reinterpret_cast<StageProgressInfo*>(lParam));
      if (st != nullptr && info && st->page == WizardPage::kStaging) {
        st->stage_status_text = info->message;
        if (info->phase == "download_source" && info->total > 0) {
          st->stage_percent = 10 + static_cast<int>((info->done * 25ULL) / info->total);
        } else if (info->phase == "download_desktop" && info->total > 0) {
          st->stage_percent = 35 + static_cast<int>((info->done * 25ULL) / info->total);
        } else if (info->phase == "download_setup") {
          st->stage_percent = 62;
        } else if (info->phase == "extract_source") {
          st->stage_percent = 68;
        } else if (info->phase == "step_b_probe") {
          st->stage_percent = 76;
        } else if (info->phase == "stage_runtime") {
          st->stage_percent = 85;
        } else if (info->phase == "shell_integration") {
          st->stage_percent = 95;
        }
        HWND pct_lbl = ::GetDlgItem(st->hwnd, kIdStagePctLabel);
        HWND lbl = ::GetDlgItem(st->hwnd, kIdStageStatus);
        HWND bar = ::GetDlgItem(st->hwnd, kIdStageBar);
        HWND log = ::GetDlgItem(st->hwnd, kIdStageLog);
        if (pct_lbl) {
          std::wstring ptxt = L"Installing Kinaiya: " + std::to_wstring(st->stage_percent) + L"%";
          ::SetWindowTextW(pct_lbl, ptxt.c_str());
        }
        if (lbl) ::SetWindowTextW(lbl, Utf8ToW(info->message).c_str());
        if (bar) ::InvalidateRect(bar, nullptr, FALSE);
        if (log && info->done == 0) {
          st->stage_log_text += info->message + "\r\n";
          int len = ::GetWindowTextLengthW(log);
          ::SendMessageW(log, EM_SETSEL, len, len);
          std::wstring line = Utf8ToW(info->message) + L"\r\n";
          ::SendMessageW(log, EM_REPLACESEL, FALSE, reinterpret_cast<LPARAM>(line.c_str()));
        }
      }
      return 0;
    }
    case WM_APP_STAGE_DONE: {
      struct StageResultMsg {
        bool ok = false;
        std::string err;
      };
      std::unique_ptr<StageResultMsg> stage_msg(reinterpret_cast<StageResultMsg*>(lParam));
      if (st != nullptr && stage_msg) {
        st->busy = false;
        st->staged_ok = stage_msg->ok;
        if (stage_msg->ok) {
          st->stage_percent = 100;
          st->stage_status_text = "Verification and runtime staging complete.";
          st->stage_log_text += "Stage 1 complete.\r\n";
          st->opts.installed_mode = true;
          BuildPage(st, false);
        } else {
          st->stage_status_text = "Staging failed: " + stage_msg->err;
          BuildPage(st, false);
          ::MessageBoxW(st->hwnd, Utf8ToW(stage_msg->err).c_str(), L"Installation Failed",
                        MB_OK | MB_ICONERROR);
        }
      }
      return 0;
    }
    case WM_DESTROY:
      ::KillTimer(hwnd, kAnimTimerId);
      ::PostQuitMessage(0);
      return 0;
  }
  return ::DefWindowProcW(hwnd, msg, wParam, lParam);
}

}  // namespace

int RunSetupWizardGui(HINSTANCE hInstance, const WizardLaunchOptions& opts) {
  INITCOMMONCONTROLSEX icc{};
  icc.dwSize = sizeof(icc);
  icc.dwICC = ICC_STANDARD_CLASSES | ICC_PROGRESS_CLASS;
  ::InitCommonControlsEx(&icc);

  auto state = std::make_unique<WizardState>();
  state->hInstance = hInstance;
  state->opts = opts;

  const wchar_t kClassName[] = L"KinaiyaSetupWizardWindow";
  WNDCLASSEXW wc{};
  wc.cbSize = sizeof(wc);
  wc.lpfnWndProc = WizardWndProc;
  wc.hInstance = hInstance;
  wc.hCursor = ::LoadCursorW(nullptr, IDC_ARROW);
  wc.hbrBackground = nullptr;
  wc.lpszClassName = kClassName;
  wc.hIcon = ::LoadIconW(hInstance, MAKEINTRESOURCEW(101));
  ::RegisterClassExW(&wc);

  UINT sys_dpi = ::GetDpiForSystem();
  int width = ::MulDiv(kWinW, static_cast<int>(sys_dpi), 96);
  int height = ::MulDiv(kWinH, static_cast<int>(sys_dpi), 96);
  int sx = (::GetSystemMetrics(SM_CXSCREEN) - width) / 2;
  int sy = (::GetSystemMetrics(SM_CYSCREEN) - height) / 2;

  HWND hwnd = ::CreateWindowExW(
      0, kClassName, L"Kinaiya Setup & Maintenance",
      WS_POPUP | WS_CLIPCHILDREN | WS_MINIMIZEBOX | WS_SYSMENU,
      sx, sy, width, height, nullptr, nullptr, hInstance, state.get());
  if (hwnd == nullptr) return 1;

  ::ShowWindow(hwnd, SW_SHOWDEFAULT);
  ::UpdateWindow(hwnd);

  MSG msg{};
  while (::GetMessageW(&msg, nullptr, 0, 0) > 0) {
    if (msg.message == WM_KEYDOWN && msg.wParam == VK_ESCAPE) {
      if (state->page == WizardPage::kCustomInstallModal ||
          state->page == WizardPage::kSettingsModal ||
          state->page == WizardPage::kUninstallConfirm) {
        SwitchPage(state.get(), state->return_page);
        continue;
      }
    }
    if (!::IsDialogMessageW(hwnd, &msg)) {
      ::TranslateMessage(&msg);
      ::DispatchMessageW(&msg);
    }
  }
  return 0;
}

}  // namespace kinaiya::setup

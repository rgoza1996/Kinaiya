#include "setup_release.h"

#include "kinaiya_win_security.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <bcrypt.h>
#include <winhttp.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cstring>
#include <unordered_set>
#include <vector>

namespace kinaiya::setup {

namespace {

constexpr std::string_view kApiBase =
    "https://api.github.com/repos/rgoza1996/Kinaiya/releases";
constexpr std::string_view kWebRoot =
    "https://github.com/rgoza1996/Kinaiya/releases";

bool IsHexLower(std::string_view s, size_t expected_len) {
  if (s.size() != expected_len) return false;
  for (char c : s) {
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
  }
  return true;
}

bool ParseCanonicalUint(std::string_view s, size_t& pos) {
  if (pos >= s.size() || s[pos] < '0' || s[pos] > '9') return false;
  char first = s[pos++];
  if (first == '0') {
    return pos >= s.size() || s[pos] < '0' || s[pos] > '9';
  }
  while (pos < s.size() && s[pos] >= '0' && s[pos] <= '9') ++pos;
  return true;
}

bool IsValidSemver(std::string_view s) {
  size_t pos = 0;
  if (!ParseCanonicalUint(s, pos)) return false;
  if (pos >= s.size() || s[pos] != '.') return false;
  ++pos;
  if (!ParseCanonicalUint(s, pos)) return false;
  if (pos >= s.size() || s[pos] != '.') return false;
  ++pos;
  if (!ParseCanonicalUint(s, pos)) return false;
  return pos == s.size();
}

bool IsValidArtifactName(std::string_view name) {
  if (name.empty() || name.size() > 200) return false;
  unsigned char first = static_cast<unsigned char>(name[0]);
  if (!((first >= 'a' && first <= 'z') || (first >= 'A' && first <= 'Z') ||
        (first >= '0' && first <= '9'))) {
    return false;
  }
  for (unsigned char c : name) {
    bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
              (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '+' ||
              c == '-';
    if (!ok) return false;
  }
  return true;
}

bool EndsWith(std::string_view s, std::string_view suffix) {
  return s.size() >= suffix.size() &&
         s.substr(s.size() - suffix.size()) == suffix;
}

std::string DeriveReleaseTag(const JsonValue& manifest) {
  std::string channel = manifest.GetString("channel");
  if (channel == "stable") {
    return "v" + manifest.GetString("version");
  }
  int64_t build = manifest.GetInt("build_number", 0);
  std::string sha = manifest.GetString("source_sha");
  return "nightly-" + std::to_string(build) + "-" + sha.substr(0, 12);
}

bool IsPositiveBoundedInt(const JsonValue* v, int64_t max_val, int64_t& out) {
  if (v == nullptr || !v->is_int()) return false;
  int64_t n = v->as_int(0);
  if (n < 1 || n > max_val) return false;
  out = n;
  return true;
}

bool ParseUrlComponents(std::string_view url,
                        std::wstring& host_out,
                        INTERNET_PORT& port_out,
                        std::wstring& path_out,
                        bool& is_https_out) {
  host_out.clear();
  path_out.clear();
  port_out = INTERNET_DEFAULT_HTTPS_PORT;
  is_https_out = false;

  std::wstring url_w;
  if (!kinaiya::win::Utf8ToWide(url, url_w)) return false;

  URL_COMPONENTS uc{};
  uc.dwStructSize = sizeof(uc);
  std::array<wchar_t, 512> host_buf{};
  std::array<wchar_t, 4096> path_buf{};
  std::array<wchar_t, 2048> extra_buf{};
  uc.lpszHostName = host_buf.data();
  uc.dwHostNameLength = static_cast<DWORD>(host_buf.size());
  uc.lpszUrlPath = path_buf.data();
  uc.dwUrlPathLength = static_cast<DWORD>(path_buf.size());
  uc.lpszExtraInfo = extra_buf.data();
  uc.dwExtraInfoLength = static_cast<DWORD>(extra_buf.size());

  if (!::WinHttpCrackUrl(url_w.c_str(), static_cast<DWORD>(url_w.size()), 0, &uc)) {
    return false;
  }
  is_https_out = (uc.nScheme == INTERNET_SCHEME_HTTPS);
  port_out = uc.nPort;
  host_out = std::wstring(uc.lpszHostName, uc.dwHostNameLength);
  path_out = std::wstring(uc.lpszUrlPath, uc.dwUrlPathLength) +
             std::wstring(uc.lpszExtraInfo, uc.dwExtraInfoLength);
  return !host_out.empty();
}

struct ScopedWinHttp {
  HINTERNET h = nullptr;
  ScopedWinHttp() = default;
  explicit ScopedWinHttp(HINTERNET handle) : h(handle) {}
  ~ScopedWinHttp() {
    if (h != nullptr) ::WinHttpCloseHandle(h);
  }
  ScopedWinHttp(const ScopedWinHttp&) = delete;
  ScopedWinHttp& operator=(const ScopedWinHttp&) = delete;
};

class ScopedSha256 {
 public:
  bool Init() {
    if (::BCryptOpenAlgorithmProvider(&alg_, BCRYPT_SHA256_ALGORITHM, nullptr, 0) != 0) {
      return false;
    }
    if (::BCryptCreateHash(alg_, &hash_, nullptr, 0, nullptr, 0, 0) != 0) {
      ::BCryptCloseAlgorithmProvider(alg_, 0);
      alg_ = nullptr;
      return false;
    }
    return true;
  }

  bool Update(const uint8_t* data, size_t len) {
    if (len == 0) return true;
    return ::BCryptHashData(hash_, const_cast<PUCHAR>(data),
                            static_cast<ULONG>(len), 0) == 0;
  }

  bool Finish(std::string& hex_out) {
    std::array<uint8_t, 32> digest{};
    if (::BCryptFinishHash(hash_, digest.data(),
                           static_cast<ULONG>(digest.size()), 0) != 0) {
      return false;
    }
    static constexpr char kHex[] = "0123456789abcdef";
    hex_out.clear();
    hex_out.reserve(64);
    for (uint8_t b : digest) {
      hex_out.push_back(kHex[(b >> 4) & 0xF]);
      hex_out.push_back(kHex[b & 0xF]);
    }
    return true;
  }

  ~ScopedSha256() {
    if (hash_ != nullptr) ::BCryptDestroyHash(hash_);
    if (alg_ != nullptr) ::BCryptCloseAlgorithmProvider(alg_, 0);
  }

 private:
  BCRYPT_ALG_HANDLE alg_ = nullptr;
  BCRYPT_HASH_HANDLE hash_ = nullptr;
};

bool HttpGetStream(
    std::string_view start_url,
    bool accept_json,
    const std::function<bool(const uint8_t*, size_t, DWORD status_code)>& chunk_cb,
    DWORD& http_status_out,
    std::string& error_out) {
  http_status_out = 0;
  error_out.clear();
  if (!IsAllowedReleaseStartUrl(start_url)) {
    error_out = "Unofficial or mutable release URL";
    return false;
  }

  ScopedWinHttp session(::WinHttpOpen(
      L"Kinaiya-setup/1", WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY,
      WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0));
  if (session.h == nullptr) {
    error_out = "Failed initializing WinHTTP session";
    return false;
  }

  DWORD protocols = WINHTTP_FLAG_SECURE_PROTOCOL_TLS1_2 |
                    WINHTTP_FLAG_SECURE_PROTOCOL_TLS1_3;
  ::WinHttpSetOption(session.h, WINHTTP_OPTION_SECURE_PROTOCOLS,
                     &protocols, sizeof(protocols));
  ::WinHttpSetTimeouts(session.h, 20000, 20000, 20000, 60000);

  std::string current_url(start_url);
  for (int hop = 0; hop <= 3; ++hop) {
    std::wstring host;
    INTERNET_PORT port = INTERNET_DEFAULT_HTTPS_PORT;
    std::wstring path;
    bool is_https = false;
    if (!ParseUrlComponents(current_url, host, port, path, is_https) || !is_https) {
      error_out = "Release URL must use HTTPS";
      return false;
    }

    ScopedWinHttp connect(::WinHttpConnect(session.h, host.c_str(), port, 0));
    if (connect.h == nullptr) {
      error_out = "Failed connecting to release host";
      return false;
    }

    ScopedWinHttp req(::WinHttpOpenRequest(
        connect.h, L"GET", path.c_str(), nullptr, WINHTTP_NO_REFERER,
        WINHTTP_DEFAULT_ACCEPT_TYPES, WINHTTP_FLAG_SECURE));
    if (req.h == nullptr) {
      error_out = "Failed creating HTTPS request";
      return false;
    }

    DWORD disable_redir = WINHTTP_DISABLE_REDIRECTS;
    ::WinHttpSetOption(req.h, WINHTTP_OPTION_DISABLE_FEATURE,
                       &disable_redir, sizeof(disable_redir));

    std::wstring headers = accept_json
                               ? L"Accept: application/json\r\n"
                               : L"Accept: application/octet-stream\r\n";
    if (!::WinHttpSendRequest(req.h, headers.c_str(),
                              static_cast<DWORD>(headers.size()),
                              WINHTTP_NO_REQUEST_DATA, 0, 0, 0) ||
        !::WinHttpReceiveResponse(req.h, nullptr)) {
      error_out = "Release feed unavailable; check network and retry";
      return false;
    }

    DWORD status = 0;
    DWORD status_len = sizeof(status);
    if (!::WinHttpQueryHeaders(req.h,
                               WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                               WINHTTP_HEADER_NAME_BY_INDEX, &status,
                               &status_len, WINHTTP_NO_HEADER_INDEX)) {
      error_out = "Failed reading HTTP status code";
      return false;
    }
    http_status_out = status;

    if (status == 301 || status == 302 || status == 303 ||
        status == 307 || status == 308) {
      if (hop == 3) {
        error_out = "Release redirect limit exceeded";
        return false;
      }
      DWORD loc_len = 0;
      ::WinHttpQueryHeaders(req.h, WINHTTP_QUERY_LOCATION,
                            WINHTTP_HEADER_NAME_BY_INDEX, nullptr,
                            &loc_len, WINHTTP_NO_HEADER_INDEX);
      if (loc_len == 0 || loc_len > 16384) {
        error_out = "Invalid or missing redirect Location";
        return false;
      }
      std::wstring loc_w(loc_len / sizeof(wchar_t), L'\0');
      if (!::WinHttpQueryHeaders(req.h, WINHTTP_QUERY_LOCATION,
                                 WINHTTP_HEADER_NAME_BY_INDEX, loc_w.data(),
                                 &loc_len, WINHTTP_NO_HEADER_INDEX)) {
        error_out = "Failed reading redirect Location";
        return false;
      }
      while (!loc_w.empty() && loc_w.back() == L'\0') loc_w.pop_back();
      std::string loc_u8;
      if (!kinaiya::win::WideToUtf8(loc_w, loc_u8) ||
          !IsAllowedReleaseRedirect(start_url, loc_u8)) {
        error_out = "Unsafe release redirect";
        return false;
      }
      current_url = std::move(loc_u8);
      continue;
    }

    if (status != 200) {
      error_out = "HTTP status " + std::to_string(status);
      return false;
    }

    std::vector<uint8_t> buf(65536);
    while (true) {
      DWORD avail = 0;
      if (!::WinHttpQueryDataAvailable(req.h, &avail)) {
        error_out = "Network read failed";
        return false;
      }
      if (avail == 0) break;
      DWORD to_read = std::min<DWORD>(avail, static_cast<DWORD>(buf.size()));
      DWORD got = 0;
      if (!::WinHttpReadData(req.h, buf.data(), to_read, &got)) {
        error_out = "Network read failed";
        return false;
      }
      if (got == 0) break;
      if (!chunk_cb(buf.data(), static_cast<size_t>(got), status)) {
        if (error_out.empty()) error_out = "Response exceeded bounds";
        return false;
      }
    }
    return true;
  }

  error_out = "Release redirect limit exceeded";
  return false;
}

bool FetchReleaseJson(std::string_view url,
                      JsonValue& out,
                      DWORD& http_status_out,
                      std::string& error_out) {
  std::string body;
  auto cb = [&](const uint8_t* data, size_t len, DWORD) -> bool {
    if (body.size() + len > kDefaultMaxJsonBytes) {
      error_out = "Release JSON exceeds size bound";
      return false;
    }
    body.append(reinterpret_cast<const char*>(data), len);
    return true;
  };
  if (!HttpGetStream(url, true, cb, http_status_out, error_out)) {
    return false;
  }
  JsonParseResult parsed = ParseStrictJson(body, kDefaultMaxJsonBytes, kMaxJsonDepth);
  if (!parsed.ok) {
    error_out = "Malformed release JSON: " + parsed.error;
    return false;
  }
  out = std::move(parsed.value);
  return true;
}

ReleaseArtifact ToArtifactStruct(const JsonValue& a) {
  ReleaseArtifact art;
  art.name = a.GetString("name");
  art.platform = a.GetString("platform");
  art.architecture = a.GetString("architecture");
  art.role = a.GetString("role");
  art.sha256 = a.GetString("sha256");
  art.size = static_cast<uint64_t>(a.GetInt("size", 0));
  art.url = a.GetString("url");
  return art;
}

void SelectReleaseArtifacts(const JsonValue& manifest, ResolvedRelease& out) {
  const auto& arr = manifest.Find("artifacts")->as_array();
  std::optional<ReleaseArtifact> win_source;
  std::optional<ReleaseArtifact> linux_source;
  for (const auto& item : arr) {
    ReleaseArtifact art = ToArtifactStruct(item);
    if (art.platform == "windows" && art.architecture == "x86_64" &&
        EndsWith(art.name, "-source.tar.gz")) {
      win_source = art;
    } else if (art.platform == "linux" && art.architecture == "any" &&
               EndsWith(art.name, "-source.tar.gz")) {
      linux_source = art;
    } else if (art.platform == "windows" && art.architecture == "x86_64" &&
               (art.role == "desktop" || EndsWith(art.name, "-desktop.zip"))) {
      out.desktop_artifact = art;
    } else if (art.platform == "windows" && art.architecture == "x86_64" &&
               (art.role == "setup" || EndsWith(art.name, "-setup.exe"))) {
      out.setup_artifact = art;
    }
  }
  if (win_source.has_value()) {
    out.source_artifact = *win_source;
  } else if (linux_source.has_value()) {
    out.source_artifact = *linux_source;
  }
}

bool ReadPlainFileBounded(const std::wstring& path,
                          size_t max_bytes,
                          std::string& out,
                          std::string& error_out) {
  out.clear();
  HANDLE h = ::CreateFileW(
      path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
      FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) {
    error_out = "Missing release-manifest.json in offline bundle";
    return false;
  }
  FILE_ATTRIBUTE_TAG_INFO tag_info{};
  if (!::GetFileInformationByHandleEx(h, FileAttributeTagInfo, &tag_info, sizeof(tag_info)) ||
      (tag_info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 ||
      (tag_info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
    ::CloseHandle(h);
    error_out = "Bundle manifest cannot be a directory or reparse point";
    return false;
  }
  LARGE_INTEGER sz{};
  if (!::GetFileSizeEx(h, &sz) || sz.QuadPart < 0 ||
      static_cast<uint64_t>(sz.QuadPart) > max_bytes) {
    ::CloseHandle(h);
    error_out = "Bundle manifest exceeds size bound";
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
      error_out = "Failed reading bundle manifest";
      return false;
    }
    off += got;
  }
  ::CloseHandle(h);
  return true;
}

}  // namespace

bool IsValidReleaseTag(std::string_view tag, std::string_view expected_channel) {
  if (expected_channel.empty() || expected_channel == "stable") {
    if (tag.size() >= 6 && tag[0] == 'v' && IsValidSemver(tag.substr(1))) {
      return true;
    }
    if (expected_channel == "stable") return false;
  }
  constexpr std::string_view kNightlyPrefix = "nightly-";
  if (tag.size() <= kNightlyPrefix.size() ||
      tag.substr(0, kNightlyPrefix.size()) != kNightlyPrefix) {
    return false;
  }
  size_t pos = kNightlyPrefix.size();
  if (pos >= tag.size() || tag[pos] < '1' || tag[pos] > '9') return false;
  size_t digits = 0;
  while (pos < tag.size() && tag[pos] >= '0' && tag[pos] <= '9') {
    ++digits;
    ++pos;
    if (digits > 19) return false;
  }
  if (pos >= tag.size() || tag[pos] != '-') return false;
  ++pos;
  return IsHexLower(tag.substr(pos), 12);
}

bool IsAllowedReleaseStartUrl(std::string_view url) {
  if (url == std::string(kApiBase) + "/latest") return true;
  std::string page_prefix = std::string(kApiBase) + "?per_page=100&page=";
  if (url.size() == page_prefix.size() + 1 &&
      url.substr(0, page_prefix.size()) == page_prefix &&
      url.back() >= '1' && url.back() <= '5') {
    return true;
  }
  std::string dl_prefix = std::string(kWebRoot) + "/download/";
  if (url.size() > dl_prefix.size() &&
      url.substr(0, dl_prefix.size()) == dl_prefix) {
    std::string_view rest = url.substr(dl_prefix.size());
    size_t slash = rest.find('/');
    if (slash == std::string_view::npos) return false;
    std::string_view tag = rest.substr(0, slash);
    std::string_view name = rest.substr(slash + 1);
    if (name.find('/') != std::string_view::npos ||
        name.find('?') != std::string_view::npos ||
        name.find('#') != std::string_view::npos) {
      return false;
    }
    return IsValidReleaseTag(tag) && IsValidArtifactName(name);
  }
  return false;
}

bool IsAllowedReleaseRedirect(std::string_view source_url,
                              std::string_view redirect_target) {
  if (!IsAllowedReleaseStartUrl(source_url)) return false;
  std::string dl_prefix = std::string(kWebRoot) + "/download/";
  if (source_url.substr(0, dl_prefix.size()) != dl_prefix) return false;
  if (redirect_target.find('#') != std::string_view::npos) return false;

  std::wstring host;
  INTERNET_PORT port = 0;
  std::wstring path;
  bool is_https = false;
  if (!ParseUrlComponents(redirect_target, host, port, path, is_https) || !is_https) {
    return false;
  }
  return host == L"release-assets.githubusercontent.com" ||
         host == L"objects.githubusercontent.com";
}

bool ValidateManifestV1(const JsonValue& manifest,
                        std::string_view expected_channel,
                        std::string& error_out) {
  error_out.clear();
  if (!manifest.is_object()) {
    error_out = "Manifest must be a JSON object";
    return false;
  }
  const JsonValue* sv = manifest.Find("schema_version");
  if (sv == nullptr || !sv->is_int() || sv->as_int(0) != 1) {
    error_out = "Unsupported manifest schema_version";
    return false;
  }
  std::string channel = manifest.GetString("channel");
  if (channel != "stable" && channel != "nightly") {
    error_out = "Unsupported release channel";
    return false;
  }
  if (!expected_channel.empty() && channel != expected_channel) {
    error_out = "Release channel mismatch";
    return false;
  }
  int64_t build_num = 0;
  if (!IsPositiveBoundedInt(manifest.Find("build_number"), INT64_MAX, build_num)) {
    error_out = "Invalid build_number";
    return false;
  }
  std::string sha = manifest.GetString("source_sha");
  if (!IsHexLower(sha, 40)) {
    error_out = "Invalid source_sha";
    return false;
  }
  std::string version = manifest.GetString("version");
  if (version.empty() || version.size() > 128) {
    error_out = "Invalid channel version";
    return false;
  }
  if (channel == "stable") {
    if (!IsValidSemver(version)) {
      error_out = "Invalid stable version format";
      return false;
    }
  } else {
    std::string suffix = "-nightly." + std::to_string(build_num) + "+" + sha.substr(0, 12);
    if (!EndsWith(version, suffix) ||
        !IsValidSemver(version.substr(0, version.size() - suffix.size()))) {
      error_out = "Invalid nightly version format";
      return false;
    }
  }
  int64_t pmin = 0, pmax = 0, sschema = 0, min_up = 0;
  if (!IsPositiveBoundedInt(manifest.Find("protocol_min"), 2147483647LL, pmin) ||
      !IsPositiveBoundedInt(manifest.Find("protocol_max"), 2147483647LL, pmax) ||
      !IsPositiveBoundedInt(manifest.Find("state_schema"), 2147483647LL, sschema) ||
      !IsPositiveBoundedInt(manifest.Find("min_updater"), 2147483647LL, min_up) ||
      pmin > pmax) {
    error_out = "Invalid protocol or schema bounds";
    return false;
  }

  const JsonValue* arts_val = manifest.Find("artifacts");
  if (arts_val == nullptr || !arts_val->is_array() ||
      arts_val->as_array().empty() || arts_val->as_array().size() > 32) {
    error_out = "Invalid artifacts list";
    return false;
  }

  std::string tag = DeriveReleaseTag(manifest);
  std::unordered_set<std::string> names;
  std::unordered_set<std::string> targets;
  bool has_linux_source = false;

  for (const auto& art : arts_val->as_array()) {
    if (!art.is_object()) {
      error_out = "Invalid artifact entry";
      return false;
    }
    std::string name = art.GetString("name");
    if (!IsValidArtifactName(name)) {
      error_out = "Invalid artifact name";
      return false;
    }
    std::string plat = art.GetString("platform");
    if (plat != "linux" && plat != "windows" && plat != "web" &&
        plat != "android" && plat != "ios") {
      error_out = "Unsupported artifact platform";
      return false;
    }
    std::string arch = art.GetString("architecture");
    if (arch != "any" && arch != "x86_64" && arch != "aarch64" && arch != "arm64") {
      error_out = "Unsupported artifact architecture";
      return false;
    }
    std::string role;
    const JsonValue* role_v = art.Find("role");
    if (role_v != nullptr && !role_v->is_null()) {
      if (!role_v->is_string()) {
        error_out = "Invalid artifact role";
        return false;
      }
      role = role_v->as_string();
      if (role != "source" && role != "web" && role != "setup" && role != "desktop") {
        error_out = "Unsupported artifact role";
        return false;
      }
    }
    if (!names.insert(name).second) {
      error_out = "Duplicate artifact name";
      return false;
    }
    std::string target_key = plat + "|" + arch + "|" + role;
    if (!targets.insert(target_key).second) {
      error_out = "Ambiguous artifact target tuple";
      return false;
    }
    std::string digest = art.GetString("sha256");
    if (!IsHexLower(digest, 64)) {
      error_out = "Invalid artifact sha256";
      return false;
    }
    int64_t sz = 0;
    if (!IsPositiveBoundedInt(art.Find("size"),
                              static_cast<int64_t>(kMaxReleaseAssetBytes), sz)) {
      error_out = "Invalid artifact size";
      return false;
    }
    std::string expected_url = std::string(kWebRoot) + "/download/" + tag + "/" + name;
    if (art.GetString("url") != expected_url) {
      error_out = "Artifact must use official repository and immutable release tag";
      return false;
    }
    if (plat == "linux" && arch == "any") {
      if (!EndsWith(name, "-source.tar.gz")) {
        error_out = "Invalid Linux source artifact format";
        return false;
      }
      has_linux_source = true;
    }
  }

  if (!has_linux_source) {
    error_out = "Missing required Linux source artifact";
    return false;
  }
  return true;
}

bool ComputeBytesSha256(const uint8_t* data, size_t len, std::string& hex_out) {
  ScopedSha256 hasher;
  if (!hasher.Init()) return false;
  if (!hasher.Update(data, len)) return false;
  return hasher.Finish(hex_out);
}

bool ComputeFileSha256(const std::wstring& path,
                       std::string& hex_out,
                       uint64_t& size_out,
                       std::string& error_out) {
  hex_out.clear();
  size_out = 0;
  error_out.clear();

  HANDLE h = ::CreateFileW(
      path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
      FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) {
    error_out = "Missing artifact file";
    return false;
  }
  FILE_ATTRIBUTE_TAG_INFO tag_info{};
  if (!::GetFileInformationByHandleEx(h, FileAttributeTagInfo, &tag_info, sizeof(tag_info)) ||
      (tag_info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 ||
      (tag_info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
    ::CloseHandle(h);
    error_out = "Artifact cannot be a directory or reparse point";
    return false;
  }

  ScopedSha256 hasher;
  if (!hasher.Init()) {
    ::CloseHandle(h);
    error_out = "Failed initializing BCrypt SHA-256 provider";
    return false;
  }
  std::vector<uint8_t> buf(1024 * 1024);
  while (true) {
    DWORD got = 0;
    if (!::ReadFile(h, buf.data(), static_cast<DWORD>(buf.size()), &got, nullptr)) {
      ::CloseHandle(h);
      error_out = "Failed reading artifact file";
      return false;
    }
    if (got == 0) break;
    size_out += got;
    if (size_out > kMaxReleaseAssetBytes) {
      ::CloseHandle(h);
      error_out = "Artifact exceeds maximum allowed size (512 MiB)";
      return false;
    }
    if (!hasher.Update(buf.data(), static_cast<size_t>(got))) {
      ::CloseHandle(h);
      error_out = "SHA-256 hash update failed";
      return false;
    }
  }
  ::CloseHandle(h);
  if (!hasher.Finish(hex_out)) {
    error_out = "SHA-256 finalization failed";
    return false;
  }
  return true;
}

bool VerifyArtifactFile(const std::wstring& path,
                        const ReleaseArtifact& artifact,
                        std::string& error_out) {
  std::string digest;
  uint64_t actual_size = 0;
  if (!ComputeFileSha256(path, digest, actual_size, error_out)) {
    return false;
  }
  if (actual_size != artifact.size) {
    error_out = "Artifact size mismatch for " + artifact.name;
    return false;
  }
  if (digest != artifact.sha256) {
    error_out = "Artifact SHA-256 mismatch for " + artifact.name;
    return false;
  }
  return true;
}

ResolvedRelease ResolveOfficialRelease(std::string_view channel) {
  ResolvedRelease res;
  if (channel != "stable" && channel != "nightly") {
    res.error = "Unsupported release channel";
    return res;
  }
  res.channel = std::string(channel);

  JsonValue meta;
  DWORD status = 0;
  std::string err;
  if (channel == "stable") {
    if (!FetchReleaseJson(std::string(kApiBase) + "/latest", meta, status, err)) {
      if (status == 404) {
        res.error = "No approved stable release is published; no fallback to main or nightly.";
      } else {
        res.error = err;
      }
      return res;
    }
  } else {
    int64_t best_build = -1;
    std::unordered_set<int64_t> seen_builds;
    bool found = false;
    for (int page = 1; page <= 5; ++page) {
      JsonValue entries;
      std::string url = std::string(kApiBase) + "?per_page=100&page=" + std::to_string(page);
      if (!FetchReleaseJson(url, entries, status, err)) {
        res.error = err;
        return res;
      }
      if (!entries.is_array() || entries.as_array().size() > 100) {
        res.error = "Invalid nightly release page";
        return res;
      }
      for (const auto& entry : entries.as_array()) {
        if (!entry.is_object()) {
          res.error = "Invalid release entry";
          return res;
        }
        if (entry.GetBool("draft", true) != false ||
            entry.GetBool("prerelease", false) != true) {
          continue;
        }
        std::string tag = entry.GetString("tag_name");
        if (tag.rfind("nightly-", 0) != 0) continue;
        if (!IsValidReleaseTag(tag, "nightly")) {
          res.error = "Invalid immutable nightly tag";
          return res;
        }
        size_t dash2 = tag.find('-', 8);
        int64_t b = std::strtoll(tag.substr(8, dash2 - 8).c_str(), nullptr, 10);
        if (!seen_builds.insert(b).second) {
          res.error = "Ambiguous nightly build identity";
          return res;
        }
        if (b > best_build) {
          best_build = b;
          meta = entry;
          found = true;
        }
      }
      if (entries.as_array().size() < 100) break;
      if (page == 5) {
        res.error = "Release pagination bound reached; cannot safely select nightly";
        return res;
      }
    }
    if (!found) {
      res.error = "No qualified nightly release is published";
      return res;
    }
  }

  if (!meta.is_object() || meta.GetBool("draft", true) != false ||
      meta.GetBool("prerelease", false) != (channel == "nightly")) {
    res.error = "Release channel or draft mismatch";
    return res;
  }
  std::string tag = meta.GetString("tag_name");
  if (!IsValidReleaseTag(tag, channel) ||
      meta.GetString("html_url") != std::string(kWebRoot) + "/tag/" + tag) {
    res.error = "Invalid immutable release origin or tag";
    return res;
  }
  const JsonValue* assets_val = meta.Find("assets");
  if (assets_val == nullptr || !assets_val->is_array() ||
      assets_val->as_array().empty() || assets_val->as_array().size() > 33) {
    res.error = "Missing or oversized release assets";
    return res;
  }

  std::vector<std::pair<std::string, const JsonValue*>> indexed;
  for (const auto& asset : assets_val->as_array()) {
    if (!asset.is_object()) {
      res.error = "Invalid release asset entry";
      return res;
    }
    std::string aname = asset.GetString("name");
    if (aname.empty() || asset.GetString("state") != "uploaded") {
      res.error = "Incomplete or invalid release asset";
      return res;
    }
    for (const auto& existing : indexed) {
      if (existing.first == aname) {
        res.error = "Ambiguous release assets";
        return res;
      }
    }
    indexed.emplace_back(aname, &asset);
  }

  const JsonValue* manifest_asset = nullptr;
  for (const auto& kv : indexed) {
    if (kv.first == "release-manifest.json") {
      manifest_asset = kv.second;
      break;
    }
  }
  if (manifest_asset == nullptr) {
    res.error = "Missing release-manifest.json asset";
    return res;
  }
  int64_t msize = manifest_asset->GetInt("size", 0);
  std::string murl = manifest_asset->GetString("browser_download_url");
  if (msize <= 0 || static_cast<size_t>(msize) > kDefaultMaxJsonBytes ||
      murl != std::string(kWebRoot) + "/download/" + tag + "/release-manifest.json") {
    res.error = "Invalid release manifest asset";
    return res;
  }

  JsonValue manifest;
  if (!FetchReleaseJson(murl, manifest, status, err)) {
    res.error = err;
    return res;
  }
  if (!ValidateManifestV1(manifest, channel, err)) {
    res.error = err;
    return res;
  }
  if (DeriveReleaseTag(manifest) != tag ||
      meta.GetString("target_commitish") != manifest.GetString("source_sha")) {
    res.error = "Manifest/tag/commitish identity mismatch";
    return res;
  }

  const auto& m_arts = manifest.Find("artifacts")->as_array();
  for (const auto& a : m_arts) {
    std::string aname = a.GetString("name");
    const JsonValue* actual = nullptr;
    for (const auto& kv : indexed) {
      if (kv.first == aname) {
        actual = kv.second;
        break;
      }
    }
    if (actual == nullptr ||
        actual->GetString("browser_download_url") != a.GetString("url") ||
        actual->GetInt("size", -1) != a.GetInt("size", -2)) {
      res.error = "Missing or inconsistent release artifact: " + aname;
      return res;
    }
  }

  res.tag = tag;
  res.version = manifest.GetString("version");
  res.build_number = manifest.GetInt("build_number", 0);
  res.source_sha = manifest.GetString("source_sha");
  res.manifest = std::move(manifest);
  SelectReleaseArtifacts(res.manifest, res);
  if (res.source_artifact.name.empty()) {
    res.error = "Missing official source artifact";
    return res;
  }
  if (!res.setup_artifact.has_value() && !res.desktop_artifact.has_value()) {
    res.error = "Latest published " + res.channel + " release (" + res.tag +
                ") does not include Windows x86_64 assets yet. "
                "Wait for the next Windows nightly release or choose an Offline Bundle in Custom Installation.";
    return res;
  }
  res.ok = true;
  return res;
}

ResolvedRelease ResolveOfflineBundle(const std::wstring& bundle_dir,
                                     std::string_view channel) {
  ResolvedRelease res;
  res.offline_bundle = true;
  res.channel = std::string(channel);

  std::wstring manifest_path = bundle_dir;
  if (!manifest_path.empty() && manifest_path.back() != L'\\' &&
      manifest_path.back() != L'/') {
    manifest_path.push_back(L'\\');
  }
  std::wstring dir_prefix = manifest_path;
  manifest_path += L"release-manifest.json";

  std::string raw;
  std::string err;
  if (!ReadPlainFileBounded(manifest_path, kDefaultMaxJsonBytes, raw, err)) {
    res.error = std::move(err);
    return res;
  }
  JsonParseResult parsed = ParseStrictJson(raw, kDefaultMaxJsonBytes, kMaxJsonDepth);
  if (!parsed.ok) {
    res.error = "Malformed offline release-manifest.json: " + parsed.error;
    return res;
  }
  if (!ValidateManifestV1(parsed.value, channel, err)) {
    res.error = std::move(err);
    return res;
  }

  res.tag = DeriveReleaseTag(parsed.value);
  res.version = parsed.value.GetString("version");
  res.build_number = parsed.value.GetInt("build_number", 0);
  res.source_sha = parsed.value.GetString("source_sha");
  res.manifest = std::move(parsed.value);
  SelectReleaseArtifacts(res.manifest, res);

  if (res.source_artifact.name.empty()) {
    res.error = "Offline bundle missing host source artifact";
    return res;
  }

  auto verify_if_present = [&](ReleaseArtifact& art, bool required) -> bool {
    std::wstring name_w;
    if (!kinaiya::win::Utf8ToWide(art.name, name_w)) {
      res.error = "Invalid artifact filename";
      return false;
    }
    std::wstring local = dir_prefix + name_w;
    DWORD attrs = ::GetFileAttributesW(local.c_str());
    if (attrs == INVALID_FILE_ATTRIBUTES) {
      if (required) {
        res.error = "Offline bundle missing required artifact: " + art.name;
        return false;
      }
      return true;
    }
    std::string verr;
    if (!VerifyArtifactFile(local, art, verr)) {
      res.error = std::move(verr);
      return false;
    }
    art.local_path = local;
    return true;
  };

  if (!verify_if_present(res.source_artifact, true)) return res;
  if (res.desktop_artifact.has_value()) {
    if (!verify_if_present(*res.desktop_artifact, false)) return res;
    if (res.desktop_artifact->local_path.empty()) res.desktop_artifact.reset();
  }
  if (res.setup_artifact.has_value()) {
    if (!verify_if_present(*res.setup_artifact, false)) return res;
    if (res.setup_artifact->local_path.empty()) res.setup_artifact.reset();
  }

  res.ok = true;
  return res;
}

bool DownloadAndVerifyArtifact(
    const ReleaseArtifact& artifact,
    const std::wstring& dest_path,
    const std::function<void(uint64_t downloaded, uint64_t total)>& progress_cb,
    std::string& error_out) {
  error_out.clear();
  if (artifact.size == 0 || artifact.size > kMaxReleaseAssetBytes) {
    error_out = "Invalid artifact size bound";
    return false;
  }

  HANDLE out_h = ::CreateFileW(
      dest_path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_NEW,
      FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (out_h == INVALID_HANDLE_VALUE) {
    error_out = "Failed creating temporary download file";
    return false;
  }

  ScopedSha256 hasher;
  if (!hasher.Init()) {
    ::CloseHandle(out_h);
    ::DeleteFileW(dest_path.c_str());
    error_out = "Failed initializing BCrypt SHA-256";
    return false;
  }

  uint64_t total = 0;
  ULONGLONG start_tick = ::GetTickCount64();
  DWORD status = 0;
  bool write_failed = false;

  auto cb = [&](const uint8_t* data, size_t len, DWORD) -> bool {
    if (::GetTickCount64() - start_tick > 600000ULL) {
      error_out = "Download time bound exceeded";
      return false;
    }
    if (total + len > artifact.size) {
      error_out = "Downloaded artifact exceeds manifest size bound";
      return false;
    }
    total += len;
    if (!hasher.Update(data, len)) {
      error_out = "SHA-256 hashing failed";
      return false;
    }
    DWORD written = 0;
    if (!::WriteFile(out_h, data, static_cast<DWORD>(len), &written, nullptr) ||
        written != len) {
      write_failed = true;
      error_out = "Failed writing downloaded artifact bytes";
      return false;
    }
    if (progress_cb) {
      progress_cb(total, artifact.size);
    }
    return true;
  };

  bool ok = HttpGetStream(artifact.url, false, cb, status, error_out);
  ::CloseHandle(out_h);

  if (!ok || write_failed) {
    ::DeleteFileW(dest_path.c_str());
    return false;
  }
  if (total != artifact.size) {
    ::DeleteFileW(dest_path.c_str());
    error_out = "Downloaded artifact size mismatch for " + artifact.name;
    return false;
  }
  std::string actual_hex;
  if (!hasher.Finish(actual_hex) || actual_hex != artifact.sha256) {
    ::DeleteFileW(dest_path.c_str());
    error_out = "Downloaded artifact SHA-256 mismatch for " + artifact.name;
    return false;
  }
  return true;
}

}  // namespace kinaiya::setup

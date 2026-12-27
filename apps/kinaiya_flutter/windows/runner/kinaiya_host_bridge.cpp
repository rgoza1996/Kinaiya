#include "kinaiya_host_bridge.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <bcrypt.h>
#include <knownfolders.h>
#include <shlobj.h>
#include <winhttp.h>

#include <algorithm>
#include <cctype>
#include <charconv>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <functional>
#include <map>
#include <memory>
#include <set>
#include <sstream>
#include <thread>
#include <utility>
#include <variant>
#include <vector>

#include "kinaiya_device_credential.h"
#include "kinaiya_win_security.h"

namespace kinaiya::win {

namespace {

constexpr size_t kMaxMetadataBytes = 4u * 1024u * 1024u;
constexpr size_t kMaxTokensFileBytes = 64u * 1024u;
constexpr size_t kMaxBridgeResponseBytes = 256u * 1024u;
constexpr int kMaxJsonDepth = 32;

// Global registry of active bridge instances so window close can cleanly shut
// down desktop-owned SupervisorJobs without needing Flutter headers.
std::mutex g_instances_mu;
std::set<KinaiyaHostBridge*> g_instances;

void EnsureWinsock() {
  static const bool initialized = []() {
    WSADATA data{};
    return ::WSAStartup(MAKEWORD(2, 2), &data) == 0;
  }();
  (void)initialized;
}

class ScopedSecretString {
 public:
  ScopedSecretString() = default;
  explicit ScopedSecretString(std::string s) : value_(std::move(s)) {}
  ~ScopedSecretString() { Clear(); }

  ScopedSecretString(const ScopedSecretString&) = delete;
  ScopedSecretString& operator=(const ScopedSecretString&) = delete;

  ScopedSecretString(ScopedSecretString&& other) noexcept
      : value_(std::move(other.value_)) {
    other.Clear();
  }
  ScopedSecretString& operator=(ScopedSecretString&& other) noexcept {
    if (this != &other) {
      Clear();
      value_ = std::move(other.value_);
      other.Clear();
    }
    return *this;
  }

  void Clear() {
    if (!value_.empty()) {
      ::SecureZeroMemory(value_.data(), value_.size());
      value_.clear();
    }
  }

  std::string& Mutable() { return value_; }
  const std::string& Get() const { return value_; }
  bool Empty() const { return value_.empty(); }

 private:
  std::string value_;
};

class ScopedSecretWString {
 public:
  ScopedSecretWString() = default;
  ~ScopedSecretWString() { Clear(); }
  ScopedSecretWString(const ScopedSecretWString&) = delete;
  ScopedSecretWString& operator=(const ScopedSecretWString&) = delete;

  void Clear() {
    if (!value_.empty()) {
      ::SecureZeroMemory(value_.data(), value_.size() * sizeof(wchar_t));
      value_.clear();
    }
  }

  std::wstring& Mutable() { return value_; }
  const std::wstring& Get() const { return value_; }

 private:
  std::wstring value_;
};

void ScrubByteVector(std::vector<uint8_t>& buf) {
  if (!buf.empty()) {
    ::SecureZeroMemory(buf.data(), buf.size());
    buf.clear();
  }
}

void ScrubString(std::string& s) {
  if (!s.empty()) {
    ::SecureZeroMemory(s.data(), s.size());
    s.clear();
  }
}

// ============================================================================
// Strict Self-Contained JSON Parser & Serializer (UTF-8, Depth & Dup-Key Safe)
// ============================================================================

struct JsonValue;
using JsonArray = std::vector<JsonValue>;
using JsonObject = std::map<std::string, JsonValue>;

struct JsonValue {
  std::variant<std::nullptr_t, bool, int64_t, double, std::string, JsonArray,
               JsonObject>
      data{nullptr};

  bool IsNull() const { return std::holds_alternative<std::nullptr_t>(data); }
  bool IsBool() const { return std::holds_alternative<bool>(data); }
  bool IsInt() const { return std::holds_alternative<int64_t>(data); }
  bool IsDouble() const { return std::holds_alternative<double>(data); }
  bool IsString() const { return std::holds_alternative<std::string>(data); }
  bool IsArray() const { return std::holds_alternative<JsonArray>(data); }
  bool IsObject() const { return std::holds_alternative<JsonObject>(data); }

  const JsonObject* AsObject() const { return std::get_if<JsonObject>(&data); }
  const JsonArray* AsArray() const { return std::get_if<JsonArray>(&data); }
  const std::string* AsString() const { return std::get_if<std::string>(&data); }
  const bool* AsBool() const { return std::get_if<bool>(&data); }
  std::optional<int64_t> AsInt64() const {
    if (const auto* i = std::get_if<int64_t>(&data)) return *i;
    return std::nullopt;
  }

  const JsonValue* Get(std::string_view key) const {
    const auto* obj = AsObject();
    if (!obj) return nullptr;
    auto it = obj->find(std::string(key));
    if (it == obj->end()) return nullptr;
    return &it->second;
  }
};

class JsonParser {
 public:
  explicit JsonParser(std::string_view src) : src_(src) {}

  bool Parse(JsonValue& out) {
    if (!IsValidStrictUtf8(src_)) return false;
    SkipWs();
    if (!ParseValue(out, 0)) return false;
    SkipWs();
    return pos_ == src_.size();
  }

 private:
  void SkipWs() {
    while (pos_ < src_.size()) {
      char c = src_[pos_];
      if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
        ++pos_;
      } else {
        break;
      }
    }
  }

  bool ParseValue(JsonValue& out, int depth) {
    if (depth > kMaxJsonDepth || pos_ >= src_.size()) return false;
    char c = src_[pos_];
    if (c == '{') return ParseObject(out, depth + 1);
    if (c == '[') return ParseArray(out, depth + 1);
    if (c == '"') {
      std::string s;
      if (!ParseString(s)) return false;
      out.data = std::move(s);
      return true;
    }
    if (c == 't') {
      if (src_.substr(pos_, 4) != "true") return false;
      pos_ += 4;
      out.data = true;
      return true;
    }
    if (c == 'f') {
      if (src_.substr(pos_, 5) != "false") return false;
      pos_ += 5;
      out.data = false;
      return true;
    }
    if (c == 'n') {
      if (src_.substr(pos_, 4) != "null") return false;
      pos_ += 4;
      out.data = nullptr;
      return true;
    }
    if (c == '-' || (c >= '0' && c <= '9')) {
      return ParseNumber(out);
    }
    return false;
  }

  bool ParseObject(JsonValue& out, int depth) {
    if (depth > kMaxJsonDepth) return false;
    ++pos_;  // '{'
    JsonObject obj;
    SkipWs();
    if (pos_ < src_.size() && src_[pos_] == '}') {
      ++pos_;
      out.data = std::move(obj);
      return true;
    }
    while (pos_ < src_.size()) {
      SkipWs();
      if (pos_ >= src_.size() || src_[pos_] != '"') return false;
      std::string key;
      if (!ParseString(key)) return false;
      SkipWs();
      if (pos_ >= src_.size() || src_[pos_] != ':') return false;
      ++pos_;
      SkipWs();
      JsonValue val;
      if (!ParseValue(val, depth)) return false;
      if (!obj.emplace(std::move(key), std::move(val)).second) {
        return false;  // Reject duplicate keys.
      }
      SkipWs();
      if (pos_ >= src_.size()) return false;
      if (src_[pos_] == '}') {
        ++pos_;
        out.data = std::move(obj);
        return true;
      }
      if (src_[pos_] != ',') return false;
      ++pos_;
    }
    return false;
  }

  bool ParseArray(JsonValue& out, int depth) {
    if (depth > kMaxJsonDepth) return false;
    ++pos_;  // '['
    JsonArray arr;
    SkipWs();
    if (pos_ < src_.size() && src_[pos_] == ']') {
      ++pos_;
      out.data = std::move(arr);
      return true;
    }
    while (pos_ < src_.size()) {
      SkipWs();
      JsonValue val;
      if (!ParseValue(val, depth)) return false;
      arr.push_back(std::move(val));
      SkipWs();
      if (pos_ >= src_.size()) return false;
      if (src_[pos_] == ']') {
        ++pos_;
        out.data = std::move(arr);
        return true;
      }
      if (src_[pos_] != ',') return false;
      ++pos_;
    }
    return false;
  }

  static bool HexVal(char c, uint32_t& out) {
    if (c >= '0' && c <= '9') {
      out = static_cast<uint32_t>(c - '0');
      return true;
    }
    if (c >= 'a' && c <= 'f') {
      out = static_cast<uint32_t>(c - 'a' + 10);
      return true;
    }
    if (c >= 'A' && c <= 'F') {
      out = static_cast<uint32_t>(c - 'A' + 10);
      return true;
    }
    return false;
  }

  bool ParseHex4(uint32_t& out) {
    if (pos_ + 4 > src_.size()) return false;
    uint32_t acc = 0;
    for (int i = 0; i < 4; ++i) {
      uint32_t nibble = 0;
      if (!HexVal(src_[pos_ + i], nibble)) return false;
      acc = (acc << 4) | nibble;
    }
    pos_ += 4;
    out = acc;
    return true;
  }

  static void AppendUtf8(uint32_t cp, std::string& out) {
    if (cp <= 0x7F) {
      out.push_back(static_cast<char>(cp));
    } else if (cp <= 0x7FF) {
      out.push_back(static_cast<char>(0xC0 | ((cp >> 6) & 0x1F)));
      out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    } else if (cp <= 0xFFFF) {
      out.push_back(static_cast<char>(0xE0 | ((cp >> 12) & 0x0F)));
      out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    } else {
      out.push_back(static_cast<char>(0xF0 | ((cp >> 18) & 0x07)));
      out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
      out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
    }
  }

  bool ParseString(std::string& out) {
    ++pos_;  // '"'
    out.clear();
    while (pos_ < src_.size()) {
      unsigned char ch = static_cast<unsigned char>(src_[pos_]);
      if (ch == '"') {
        ++pos_;
        return true;
      }
      if (ch < 0x20) return false;
      if (ch == '\\') {
        ++pos_;
        if (pos_ >= src_.size()) return false;
        char esc = src_[pos_++];
        switch (esc) {
          case '"': out.push_back('"'); break;
          case '\\': out.push_back('\\'); break;
          case '/': out.push_back('/'); break;
          case 'b': out.push_back('\b'); break;
          case 'f': out.push_back('\f'); break;
          case 'n': out.push_back('\n'); break;
          case 'r': out.push_back('\r'); break;
          case 't': out.push_back('\t'); break;
          case 'u': {
            uint32_t u1 = 0;
            if (!ParseHex4(u1)) return false;
            if (u1 >= 0xD800 && u1 <= 0xDBFF) {
              if (pos_ + 2 > src_.size() || src_[pos_] != '\\' ||
                  src_[pos_ + 1] != 'u') {
                return false;
              }
              pos_ += 2;
              uint32_t u2 = 0;
              if (!ParseHex4(u2) || u2 < 0xDC00 || u2 > 0xDFFF) return false;
              uint32_t cp =
                  0x10000 + (((u1 - 0xD800) << 10) | (u2 - 0xDC00));
              AppendUtf8(cp, out);
            } else if (u1 >= 0xDC00 && u1 <= 0xDFFF) {
              return false;
            } else {
              AppendUtf8(u1, out);
            }
            break;
          }
          default: return false;
        }
      } else {
        out.push_back(static_cast<char>(ch));
        ++pos_;
      }
    }
    return false;
  }

  bool ParseNumber(JsonValue& out) {
    const size_t start = pos_;
    if (src_[pos_] == '-') ++pos_;
    if (pos_ >= src_.size()) return false;
    if (src_[pos_] == '0') {
      ++pos_;
    } else if (src_[pos_] >= '1' && src_[pos_] <= '9') {
      while (pos_ < src_.size() && src_[pos_] >= '0' && src_[pos_] <= '9') {
        ++pos_;
      }
    } else {
      return false;
    }
    bool is_float = false;
    if (pos_ < src_.size() && src_[pos_] == '.') {
      is_float = true;
      ++pos_;
      if (pos_ >= src_.size() || src_[pos_] < '0' || src_[pos_] > '9') {
        return false;
      }
      while (pos_ < src_.size() && src_[pos_] >= '0' && src_[pos_] <= '9') {
        ++pos_;
      }
    }
    if (pos_ < src_.size() && (src_[pos_] == 'e' || src_[pos_] == 'E')) {
      is_float = true;
      ++pos_;
      if (pos_ < src_.size() && (src_[pos_] == '+' || src_[pos_] == '-')) {
        ++pos_;
      }
      if (pos_ >= src_.size() || src_[pos_] < '0' || src_[pos_] > '9') {
        return false;
      }
      while (pos_ < src_.size() && src_[pos_] >= '0' && src_[pos_] <= '9') {
        ++pos_;
      }
    }
    std::string_view token = src_.substr(start, pos_ - start);
    if (!is_float) {
      int64_t iv = 0;
      auto res = std::from_chars(token.data(), token.data() + token.size(), iv);
      if (res.ec == std::errc() && res.ptr == token.data() + token.size()) {
        out.data = iv;
        return true;
      }
    }
    std::string copy(token);
    char* end_ptr = nullptr;
    double dv = std::strtod(copy.c_str(), &end_ptr);
    if (end_ptr != copy.c_str() + copy.size() || !std::isfinite(dv)) {
      return false;
    }
    out.data = dv;
    return true;
  }

  std::string_view src_;
  size_t pos_ = 0;
};

bool ParseJsonStrict(std::string_view raw, JsonValue& out) {
  JsonParser parser(raw);
  return parser.Parse(out);
}

void AppendJsonEscaped(std::string_view s, std::string& out) {
  out.push_back('"');
  for (unsigned char c : s) {
    switch (c) {
      case '"': out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\b': out += "\\b"; break;
      case '\f': out += "\\f"; break;
      case '\n': out += "\\n"; break;
      case '\r': out += "\\r"; break;
      case '\t': out += "\\t"; break;
      default:
        if (c < 0x20) {
          char buf[7]{};
          std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned>(c));
          out += buf;
        } else {
          out.push_back(static_cast<char>(c));
        }
        break;
    }
  }
  out.push_back('"');
}

// ============================================================================
// Path, Reparse-Point, ACL, SHA-256 & Validation Helpers
// ============================================================================

std::string AsciiLower(std::string_view in) {
  std::string out(in);
  for (char& c : out) {
    if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
  }
  return out;
}

std::wstring WideLower(std::wstring_view in) {
  std::wstring out(in);
  for (wchar_t& c : out) {
    if (c >= L'A' && c <= L'Z') c = static_cast<wchar_t>(c - L'A' + L'a');
  }
  return out;
}

bool ContainsControlChars(std::string_view s) {
  for (unsigned char c : s) {
    if (c < 32) return true;
  }
  return false;
}

bool IsAbsoluteWindowsPath(std::wstring_view p) {
  if (p.size() < 3) return false;
  wchar_t drive = p[0];
  bool is_alpha = (drive >= L'A' && drive <= L'Z') ||
                  (drive >= L'a' && drive <= L'z');
  return is_alpha && p[1] == L':' && (p[2] == L'\\' || p[2] == L'/');
}

std::wstring NormalizeWinPath(std::wstring path) {
  for (wchar_t& c : path) {
    if (c == L'/') c = L'\\';
  }
  while (path.size() > 3 && path.back() == L'\\') {
    path.pop_back();
  }
  return path;
}

bool SameWinPath(std::wstring_view a, std::wstring_view b) {
  return WideLower(NormalizeWinPath(std::wstring(a))) ==
         WideLower(NormalizeWinPath(std::wstring(b)));
}

bool IsPathSameOrUnder(std::wstring_view candidate, std::wstring_view parent) {
  std::wstring c = WideLower(NormalizeWinPath(std::wstring(candidate)));
  std::wstring p = WideLower(NormalizeWinPath(std::wstring(parent)));
  if (c == p) return true;
  if (p.empty()) return false;
  if (p.back() != L'\\') p.push_back(L'\\');
  return c.size() > p.size() && c.compare(0, p.size(), p) == 0;
}

bool HasReparsePointAncestor(const std::wstring& path) {
  if (path.empty()) return true;
  std::wstring norm = NormalizeWinPath(path);
  size_t i = 0;
  std::wstring cur;
  if (norm.size() >= 3 && norm[1] == L':' && norm[2] == L'\\') {
    cur = norm.substr(0, 3);
    DWORD root_attrs = ::GetFileAttributesW(cur.c_str());
    if (root_attrs != INVALID_FILE_ATTRIBUTES &&
        (root_attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
      return true;
    }
    i = 3;
  }
  while (i <= norm.size()) {
    size_t next = norm.find(L'\\', i);
    std::wstring seg = (next == std::wstring::npos)
                           ? norm.substr(i)
                           : norm.substr(i, next - i);
    if (!seg.empty()) {
      if (seg == L"." || seg == L"..") return true;
      if (!cur.empty() && cur.back() != L'\\') cur.push_back(L'\\');
      cur += seg;
      DWORD attrs = ::GetFileAttributesW(cur.c_str());
      if (attrs != INVALID_FILE_ATTRIBUTES &&
          (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
        return true;
      }
    }
    if (next == std::wstring::npos) break;
    i = next + 1;
  }
  return false;
}

bool IsHexLower32(std::string_view s) {
  if (s.size() != 32) return false;
  for (char c : s) {
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return false;
  }
  return true;
}

bool IsHex64(std::string_view s) {
  if (s.size() != 64) return false;
  for (char c : s) {
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
          (c >= 'A' && c <= 'F'))) {
      return false;
    }
  }
  return true;
}

bool ReadOwnerJsonFile(const std::wstring& path,
                       size_t max_bytes,
                       JsonValue& json_out,
                       ReadFileStatus& status_out) {
  json_out = JsonValue{};
  if (HasReparsePointAncestor(path)) {
    status_out = ReadFileStatus::kSecurityError;
    return false;
  }
  std::vector<uint8_t> bytes;
  status_out = ReadOwnerOnlyBytes(path, max_bytes, bytes);
  if (status_out != ReadFileStatus::kOk) {
    ScrubByteVector(bytes);
    return false;
  }
  std::string_view text(reinterpret_cast<const char*>(bytes.data()),
                        bytes.size());
  bool parsed = ParseJsonStrict(text, json_out);
  ScrubByteVector(bytes);
  return parsed;
}

std::string RedactServiceUrl(std::string_view raw) {
  std::wstring host;
  uint16_t port = 0;
  bool is_https = false;
  std::string base_path;
  if (IsLoopbackServiceUrl(raw, host, port, is_https, base_path)) {
    std::string utf8_host;
    WideToUtf8(host, utf8_host);
    if (utf8_host.find(':') != std::string::npos && utf8_host.front() != '[') {
      utf8_host = "[" + utf8_host + "]";
    }
    return std::string(is_https ? "https://" : "http://") + utf8_host + ":" +
           std::to_string(port) + base_path;
  }
  // Strip any query/fragment/userinfo from non-loopback HTTPS URLs for display.
  std::string cleaned(raw);
  auto qpos = cleaned.find_first_of("?#");
  if (qpos != std::string::npos) cleaned.resize(qpos);
  auto scheme_end = cleaned.find("://");
  if (scheme_end != std::string::npos) {
    auto auth_start = scheme_end + 3;
    auto path_start = cleaned.find('/', auth_start);
    auto at_pos = cleaned.find('@', auth_start);
    if (at_pos != std::string::npos &&
        (path_start == std::string::npos || at_pos < path_start)) {
      cleaned.erase(auth_start, at_pos + 1 - auth_start);
    }
  }
  return cleaned;
}

bool ValidatePortInt(int64_t val, int& port_out) {
  if (val < 1 || val > 65535) return false;
  port_out = static_cast<int>(val);
  return true;
}

bool ExtractPortFromConfig(const JsonValue& config,
                           std::string_view service,
                           int default_port,
                           int& port_out) {
  std::string port_key = std::string(service) + "_port";
  if (const JsonValue* pv = config.Get(port_key)) {
    if (!pv->IsNull()) {
      auto iv = pv->AsInt64();
      return iv.has_value() && ValidatePortInt(*iv, port_out);
    }
  }
  std::string url_key = std::string(service) + "_url";
  if (const JsonValue* uv = config.Get(url_key)) {
    if (const auto* s = uv->AsString()) {
      if (!s->empty()) {
        std::wstring host;
        uint16_t port = 0;
        bool is_https = false;
        std::string base_path;
        if (!IsLoopbackServiceUrl(*s, host, port, is_https, base_path)) {
          return false;
        }
        port_out = static_cast<int>(port);
        return true;
      }
    }
  }
  port_out = default_port;
  return true;
}

std::string ModeFromBooleans(bool agent, bool converse, bool decisions) {
  if (!agent && !converse && !decisions) return "core";
  if (agent && !converse && !decisions) return "agent";
  if (!agent && !converse && decisions) return "decisions";
  if (agent && !converse && decisions) return "agent-decisions";
  if (!agent && converse && decisions) return "converse-decisions";
  if (agent && converse && decisions) return "all";
  return "";
}

bool ParseTopologyFromConfig(const JsonValue& config,
                             SubsystemTopologyInfo& out) {
  const JsonValue* dist = config.Get("distribution");
  if (dist == nullptr) {
    out = SubsystemTopologyInfo{true, false, false, "agent"};
    return true;
  }
  if (!dist->IsObject()) return false;
  bool agent = true;
  bool converse = false;
  if (const JsonValue* av = dist->Get("agent")) {
    if (!av->IsBool()) return false;
    agent = *av->AsBool();
  }
  if (const JsonValue* cv = dist->Get("converse")) {
    if (!cv->IsBool()) return false;
    converse = *cv->AsBool();
  }
  bool decisions = converse;
  if (const JsonValue* dv = dist->Get("decisions")) {
    if (!dv->IsBool()) return false;
    decisions = *dv->AsBool();
  }
  if (converse && !decisions) return false;
  std::string mode = ModeFromBooleans(agent, converse, decisions);
  if (mode.empty()) return false;
  out = SubsystemTopologyInfo{agent, converse, decisions, std::move(mode)};
  return true;
}

// ============================================================================
// WinHTTP Loopback Client Helpers
// ============================================================================

struct HttpResponse {
  bool transport_ok = false;
  DWORD status_code = 0;
  std::string body;
};

HttpResponse WinHttpLoopbackRequest(const std::wstring& host,
                                    uint16_t port,
                                    bool is_https,
                                    const std::wstring& method,
                                    const std::wstring& path,
                                    const std::wstring& headers,
                                    const std::string* body,
                                    DWORD timeout_ms) {
  HttpResponse res;
  HINTERNET session = ::WinHttpOpen(
      L"KinaiyaDesktop/1.0", WINHTTP_ACCESS_TYPE_NO_PROXY,
      WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
  if (!session) return res;

  ::WinHttpSetTimeouts(session, static_cast<int>(timeout_ms),
                       static_cast<int>(timeout_ms),
                       static_cast<int>(timeout_ms),
                       static_cast<int>(timeout_ms));

  HINTERNET connect = ::WinHttpConnect(session, host.c_str(), port, 0);
  if (!connect) {
    ::WinHttpCloseHandle(session);
    return res;
  }

  DWORD open_flags = is_https ? WINHTTP_FLAG_SECURE : 0;
  HINTERNET request = ::WinHttpOpenRequest(
      connect, method.c_str(), path.c_str(), nullptr, WINHTTP_NO_REFERER,
      WINHTTP_DEFAULT_ACCEPT_TYPES, open_flags);
  if (!request) {
    ::WinHttpCloseHandle(connect);
    ::WinHttpCloseHandle(session);
    return res;
  }

  DWORD redirect_policy = WINHTTP_OPTION_REDIRECT_POLICY_NEVER;
  ::WinHttpSetOption(request, WINHTTP_OPTION_REDIRECT_POLICY, &redirect_policy,
                     sizeof(redirect_policy));

  LPCWSTR hdr_ptr = headers.empty() ? WINHTTP_NO_ADDITIONAL_HEADERS
                                    : headers.c_str();
  DWORD hdr_len = headers.empty() ? 0 : static_cast<DWORD>(headers.size());
  LPVOID body_ptr =
      (body != nullptr && !body->empty()) ? const_cast<char*>(body->data())
                                          : WINHTTP_NO_REQUEST_DATA;
  DWORD body_len =
      (body != nullptr && !body->empty()) ? static_cast<DWORD>(body->size())
                                          : 0;

  if (!::WinHttpSendRequest(request, hdr_ptr, hdr_len, body_ptr, body_len,
                            body_len, 0) ||
      !::WinHttpReceiveResponse(request, nullptr)) {
    ::WinHttpCloseHandle(request);
    ::WinHttpCloseHandle(connect);
    ::WinHttpCloseHandle(session);
    return res;
  }

  DWORD status_code = 0;
  DWORD status_size = sizeof(status_code);
  if (!::WinHttpQueryHeaders(
          request, WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
          WINHTTP_HEADER_NAME_BY_INDEX, &status_code, &status_size,
          WINHTTP_NO_HEADER_INDEX)) {
    ::WinHttpCloseHandle(request);
    ::WinHttpCloseHandle(connect);
    ::WinHttpCloseHandle(session);
    return res;
  }

  res.transport_ok = true;
  res.status_code = status_code;

  constexpr size_t kMaxHttpRespBytes = 256u * 1024u;
  while (true) {
    DWORD avail = 0;
    if (!::WinHttpQueryDataAvailable(request, &avail)) {
      res.transport_ok = false;
      break;
    }
    if (avail == 0) break;
    if (res.body.size() + avail > kMaxHttpRespBytes) {
      res.transport_ok = false;
      break;
    }
    std::string chunk(avail, '\0');
    DWORD read = 0;
    if (!::WinHttpReadData(request, chunk.data(), avail, &read)) {
      res.transport_ok = false;
      break;
    }
    chunk.resize(read);
    res.body += chunk;
    ScrubString(chunk);
  }

  ::WinHttpCloseHandle(request);
  ::WinHttpCloseHandle(connect);
  ::WinHttpCloseHandle(session);
  return res;
}

// ============================================================================
// Subprocess Pipe Helper for setup_bridge / effective_config
// ============================================================================

bool RunProcessStdinStdout(const std::wstring& exe_path,
                           const std::wstring& cmd_line,
                           const std::wstring& working_dir,
                           const std::string& stdin_payload,
                           DWORD timeout_ms,
                           std::string& stdout_out,
                           DWORD& exit_code_out) {
  stdout_out.clear();
  exit_code_out = 1;

  SECURITY_ATTRIBUTES sa{};
  sa.nLength = sizeof(sa);
  sa.bInheritHandle = TRUE;

  HANDLE in_read = nullptr, in_write = nullptr;
  HANDLE out_read = nullptr, out_write = nullptr;
  if (!::CreatePipe(&in_read, &in_write, &sa, 0)) return false;
  if (!::CreatePipe(&out_read, &out_write, &sa, 0)) {
    ::CloseHandle(in_read);
    ::CloseHandle(in_write);
    return false;
  }
  ::SetHandleInformation(in_write, HANDLE_FLAG_INHERIT, 0);
  ::SetHandleInformation(out_read, HANDLE_FLAG_INHERIT, 0);

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  si.dwFlags = STARTF_USESTDHANDLES;
  si.hStdInput = in_read;
  si.hStdOutput = out_write;
  si.hStdError = out_write;

  PROCESS_INFORMATION pi{};
  std::wstring mutable_cmd = cmd_line;
  BOOL created = ::CreateProcessW(
      exe_path.c_str(), mutable_cmd.data(), nullptr, nullptr, TRUE,
      CREATE_NO_WINDOW, nullptr,
      working_dir.empty() ? nullptr : working_dir.c_str(), &si, &pi);

  ::CloseHandle(in_read);
  ::CloseHandle(out_write);

  if (!created) {
    ::CloseHandle(in_write);
    ::CloseHandle(out_read);
    return false;
  }

  size_t off = 0;
  while (off < stdin_payload.size()) {
    DWORD written = 0;
    DWORD chunk = static_cast<DWORD>(stdin_payload.size() - off);
    if (!::WriteFile(in_write, stdin_payload.data() + off, chunk, &written,
                     nullptr) ||
        written == 0) {
      break;
    }
    off += written;
  }
  ::CloseHandle(in_write);

  std::string captured;
  std::thread reader([out_read, &captured]() {
    char buf[4096];
    DWORD got = 0;
    while (::ReadFile(out_read, buf, sizeof(buf), &got, nullptr) && got > 0) {
      if (captured.size() + got <= kMaxBridgeResponseBytes) {
        captured.append(buf, got);
      }
    }
  });

  DWORD wait_res = ::WaitForSingleObject(pi.hProcess, timeout_ms);
  if (wait_res == WAIT_TIMEOUT) {
    ::TerminateProcess(pi.hProcess, 1);
    ::WaitForSingleObject(pi.hProcess, 1000);
    ::CloseHandle(out_read);
    if (reader.joinable()) reader.join();
    ::CloseHandle(pi.hThread);
    ::CloseHandle(pi.hProcess);
    return false;
  }

  ::GetExitCodeProcess(pi.hProcess, &exit_code_out);
  ::CloseHandle(pi.hThread);
  ::CloseHandle(pi.hProcess);
  if (reader.joinable()) reader.join();
  ::CloseHandle(out_read);

  stdout_out = std::move(captured);
  return true;
}

std::vector<wchar_t> BuildChildEnvironmentBlock(
    const std::vector<std::pair<std::wstring, std::wstring>>& overrides) {
  std::map<std::wstring, std::pair<std::wstring, std::wstring>, std::less<>>
      env_map;
  LPWCH raw_env = ::GetEnvironmentStringsW();
  if (raw_env != nullptr) {
    const wchar_t* cur = raw_env;
    while (*cur != L'\0') {
      std::wstring entry(cur);
      cur += entry.size() + 1;
      auto eq = entry.find(L'=');
      if (eq != std::wstring::npos && eq > 0) {
        std::wstring key = entry.substr(0, eq);
        std::wstring val = entry.substr(eq + 1);
        env_map[WideLower(key)] = {std::move(key), std::move(val)};
      }
    }
    ::FreeEnvironmentStringsW(raw_env);
  }
  for (const auto& kv : overrides) {
    env_map[WideLower(kv.first)] = kv;
  }
  std::vector<wchar_t> block;
  for (const auto& item : env_map) {
    const std::wstring line = item.second.first + L"=" + item.second.second;
    block.insert(block.end(), line.begin(), line.end());
    block.push_back(L'\0');
  }
  block.push_back(L'\0');
  return block;
}

}  // namespace

struct KinaiyaHostBridge::ResolvedInstallContext {
  std::wstring kinaiya_root;
  std::wstring app_dir;
  std::wstring install_dir;
  std::wstring data_dir;
  std::wstring config_path;
  std::wstring workspace_dir;
  std::wstring cache_dir;
  std::wstring bin_dir;
  std::wstring generation_id;
  std::wstring generation_dir;
  std::wstring source_dir;
  std::string setup_sha256;
  bool has_layout = false;
  bool has_generation = false;
  bool has_config = false;
};

bool IsLoopbackServiceUrl(std::string_view url,
                          std::wstring& host_out,
                          uint16_t& port_out,
                          bool& is_https_out,
                          std::string& base_path_out) {
  host_out.clear();
  port_out = 0;
  is_https_out = false;
  base_path_out.clear();

  if (url.empty() || url.size() > 1024) return false;
  for (unsigned char c : url) {
    if (c <= 32 || c == 127 || c == '\\') return false;
  }
  if (url.find('?') != std::string_view::npos ||
      url.find('#') != std::string_view::npos) {
    return false;
  }

  size_t pos = 0;
  if (url.substr(0, 7) == "http://") {
    is_https_out = false;
    pos = 7;
  } else if (url.substr(0, 8) == "https://") {
    is_https_out = true;
    pos = 8;
  } else {
    return false;
  }

  size_t path_start = url.find('/', pos);
  std::string_view authority =
      (path_start == std::string_view::npos)
          ? url.substr(pos)
          : url.substr(pos, path_start - pos);
  std::string_view path =
      (path_start == std::string_view::npos) ? "" : url.substr(path_start);

  if (authority.empty() || authority.find('@') != std::string_view::npos) {
    return false;
  }

  std::string host_utf8;
  std::string_view port_str;
  if (authority.front() == '[') {
    size_t close_br = authority.find(']');
    if (close_br == std::string_view::npos || close_br <= 1) return false;
    host_utf8 = std::string(authority.substr(1, close_br - 1));
    std::string_view rest = authority.substr(close_br + 1);
    if (!rest.empty()) {
      if (rest.front() != ':') return false;
      port_str = rest.substr(1);
    }
  } else {
    size_t colon = authority.find(':');
    if (colon != std::string_view::npos) {
      host_utf8 = std::string(authority.substr(0, colon));
      port_str = authority.substr(colon + 1);
      if (host_utf8.find(':') != std::string::npos) return false;
    } else {
      host_utf8 = std::string(authority);
    }
  }

  std::string host_lower = AsciiLower(host_utf8);
  if (host_lower != "127.0.0.1" && host_lower != "localhost" &&
      host_lower != "::1") {
    return false;
  }

  if (port_str.empty()) return false;
  int parsed_port = 0;
  auto pr = std::from_chars(port_str.data(), port_str.data() + port_str.size(),
                            parsed_port);
  if (pr.ec != std::errc() || pr.ptr != port_str.data() + port_str.size() ||
      parsed_port < 1 || parsed_port > 65535) {
    return false;
  }

  // Validate path has no '//' or dot segments.
  if (path.find("//") != std::string_view::npos) return false;
  std::string clean_path(path);
  while (!clean_path.empty() && clean_path.back() == '/') {
    clean_path.pop_back();
  }
  if (!clean_path.empty()) {
    size_t start = 1;
    while (start <= clean_path.size()) {
      size_t slash = clean_path.find('/', start);
      std::string_view seg = (slash == std::string::npos)
                                 ? std::string_view(clean_path).substr(start)
                                 : std::string_view(clean_path)
                                       .substr(start, slash - start);
      if (seg == "." || seg == ".." || seg.find('%') != std::string_view::npos) {
        return false;
      }
      if (slash == std::string::npos) break;
      start = slash + 1;
    }
  }

  if (!Utf8ToWide(host_lower, host_out)) return false;
  port_out = static_cast<uint16_t>(parsed_port);
  base_path_out = std::move(clean_path);
  return true;
}

bool ComputeFileSha256Hex(HANDLE file_handle, std::string& sha256_hex_out) {
  sha256_hex_out.clear();
  if (file_handle == nullptr || file_handle == INVALID_HANDLE_VALUE) {
    return false;
  }

  LARGE_INTEGER zero{};
  if (!::SetFilePointerEx(file_handle, zero, nullptr, FILE_BEGIN)) {
    return false;
  }

  BCRYPT_ALG_HANDLE alg = nullptr;
  BCRYPT_HASH_HANDLE hash = nullptr;
  NTSTATUS st =
      ::BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, nullptr, 0);
  if (st < 0 || !alg) return false;

  DWORD obj_len = 0, cb_data = 0;
  DWORD digest_len = 0;
  st = ::BCryptGetProperty(alg, BCRYPT_OBJECT_LENGTH,
                           reinterpret_cast<PUCHAR>(&obj_len), sizeof(obj_len),
                           &cb_data, 0);
  if (st < 0 || obj_len == 0) {
    ::BCryptCloseAlgorithmProvider(alg, 0);
    return false;
  }
  st = ::BCryptGetProperty(alg, BCRYPT_HASH_LENGTH,
                           reinterpret_cast<PUCHAR>(&digest_len),
                           sizeof(digest_len), &cb_data, 0);
  if (st < 0 || digest_len != 32) {
    ::BCryptCloseAlgorithmProvider(alg, 0);
    return false;
  }

  std::vector<uint8_t> hash_obj(obj_len);
  std::vector<uint8_t> digest(digest_len);
  st = ::BCryptCreateHash(alg, &hash, hash_obj.data(), obj_len, nullptr, 0, 0);
  if (st < 0 || !hash) {
    ::BCryptCloseAlgorithmProvider(alg, 0);
    return false;
  }

  bool ok = true;
  std::vector<uint8_t> buf(65536);
  while (true) {
    DWORD got = 0;
    if (!::ReadFile(file_handle, buf.data(), static_cast<DWORD>(buf.size()),
                    &got, nullptr)) {
      ok = false;
      break;
    }
    if (got == 0) break;
    if (::BCryptHashData(hash, buf.data(), got, 0) < 0) {
      ok = false;
      break;
    }
  }
  if (ok) {
    if (::BCryptFinishHash(hash, digest.data(), digest_len, 0) < 0) {
      ok = false;
    }
  }

  ::BCryptDestroyHash(hash);
  ::BCryptCloseAlgorithmProvider(alg, 0);
  if (!ok) return false;

  static constexpr char kHex[] = "0123456789abcdef";
  sha256_hex_out.reserve(64);
  for (uint8_t b : digest) {
    sha256_hex_out.push_back(kHex[(b >> 4) & 0xF]);
    sha256_hex_out.push_back(kHex[b & 0xF]);
  }
  return true;
}

void ShutdownOwnedLocalHosts() {
  std::vector<KinaiyaHostBridge*> snapshot;
  {
    std::lock_guard<std::mutex> lock(g_instances_mu);
    snapshot.assign(g_instances.begin(), g_instances.end());
  }
  for (KinaiyaHostBridge* inst : snapshot) {
    if (inst != nullptr) {
      inst->StopLocalHost();
    }
  }
}

KinaiyaHostBridge::KinaiyaHostBridge(HostBridgeOptions options)
    : options_(std::move(options)) {
  std::lock_guard<std::mutex> lock(g_instances_mu);
  g_instances.insert(this);
}

KinaiyaHostBridge::~KinaiyaHostBridge() {
  {
    std::lock_guard<std::mutex> lock(g_instances_mu);
    g_instances.erase(this);
  }
  StopLocalHost();
}

bool KinaiyaHostBridge::ResolveKinaiyaRoot(std::wstring& root_out) const {
  root_out.clear();
  if (!options_.kinaiya_root_override.empty()) {
    root_out = NormalizeWinPath(options_.kinaiya_root_override);
    return !root_out.empty();
  }
  std::wstring app_dir;
  if (!DefaultKinaiyaAppDataDir(app_dir)) return false;
  // DefaultKinaiyaAppDataDir returns %LOCALAPPDATA%\Kinaiya\app; strip \app.
  size_t pos = app_dir.find_last_of(L"\\/");
  if (pos == std::wstring::npos) return false;
  root_out = app_dir.substr(0, pos);
  return !root_out.empty();
}

bool KinaiyaHostBridge::ResolveAppDataDir(std::wstring& app_dir_out) const {
  app_dir_out.clear();
  if (!options_.app_data_override.empty()) {
    app_dir_out = NormalizeWinPath(options_.app_data_override);
    return !app_dir_out.empty();
  }
  if (!options_.kinaiya_root_override.empty()) {
    app_dir_out = NormalizeWinPath(options_.kinaiya_root_override) + L"\\app";
    return true;
  }
  return DefaultKinaiyaAppDataDir(app_dir_out);
}

bool KinaiyaHostBridge::ResolveEffectiveConfigViaPython(
    const ResolvedInstallContext& ctx,
    SubsystemTopologyInfo& topology_out,
    ServicePortsInfo& ports_out) const {
  if (!ctx.has_generation || ctx.generation_dir.empty() ||
      ctx.source_dir.empty()) {
    return false;
  }
  const std::wstring py_exe =
      ctx.generation_dir + L"\\runtime\\Scripts\\python.exe";
  if (WideLower(py_exe).find(L"windowsapps") != std::wstring::npos ||
      HasReparsePointAncestor(py_exe) ||
      ::GetFileAttributesW(py_exe.c_str()) == INVALID_FILE_ATTRIBUTES) {
    return false;
  }
  if (HasReparsePointAncestor(ctx.source_dir)) return false;

  const std::wstring bridge_py =
      ctx.source_dir + L"\\services\\distribution\\setup_bridge.py";
  if (::GetFileAttributesW(bridge_py.c_str()) != INVALID_FILE_ATTRIBUTES &&
      !HasReparsePointAncestor(bridge_py)) {
    std::string install_u8, data_u8, config_u8, ws_u8, cache_u8, bin_u8;
    if (!WideToUtf8(ctx.install_dir, install_u8) ||
        !WideToUtf8(ctx.data_dir, data_u8) ||
        !WideToUtf8(ctx.config_path, config_u8) ||
        !WideToUtf8(ctx.workspace_dir, ws_u8) ||
        !WideToUtf8(ctx.cache_dir, cache_u8) ||
        !WideToUtf8(ctx.bin_dir, bin_u8)) {
      return false;
    }
    std::string stdin_json = "{\"layout\":{\"install\":";
    AppendJsonEscaped(install_u8, stdin_json);
    stdin_json += ",\"data\":";
    AppendJsonEscaped(data_u8, stdin_json);
    stdin_json += ",\"config\":";
    AppendJsonEscaped(config_u8, stdin_json);
    stdin_json += ",\"workspace\":";
    AppendJsonEscaped(ws_u8, stdin_json);
    stdin_json += ",\"cache\":";
    AppendJsonEscaped(cache_u8, stdin_json);
    stdin_json += ",\"bin\":";
    AppendJsonEscaped(bin_u8, stdin_json);
    stdin_json += "}}";

    std::wstring cmd = L"\"" + py_exe + L"\" -I -X utf8 \"" + bridge_py +
                       L"\" --action load_defaults";
    std::string stdout_str;
    DWORD exit_code = 1;
    if (RunProcessStdinStdout(py_exe, cmd, ctx.source_dir, stdin_json, 5000,
                              stdout_str, exit_code) &&
        exit_code == 0) {
      JsonValue resp;
      if (ParseJsonStrict(stdout_str, resp)) {
        const JsonValue* okv = resp.Get("ok");
        const JsonValue* topov = resp.Get("effective_topology");
        const JsonValue* portsv = resp.Get("ports");
        if (okv && okv->IsBool() && *okv->AsBool() && topov &&
            topov->IsObject() && portsv && portsv->IsObject()) {
          const auto* av = topov->Get("agent");
          const auto* cv = topov->Get("converse");
          const auto* dv = topov->Get("decisions");
          if (av && av->IsBool() && cv && cv->IsBool() && dv && dv->IsBool()) {
            bool agent = *av->AsBool();
            bool converse = *cv->AsBool();
            bool decisions = *dv->AsBool();
            std::string mode = ModeFromBooleans(agent, converse, decisions);
            if (!mode.empty()) {
              ServicePortsInfo parsed_ports;
              auto s_port =
                  portsv->Get("session") ? portsv->Get("session")->AsInt64()
                                         : std::nullopt;
              if (s_port.has_value() &&
                  ValidatePortInt(*s_port, parsed_ports.session)) {
                bool ports_valid = true;
                if (agent) {
                  int p = 8761;
                  if (const auto* ap = portsv->Get("agent")) {
                    auto iv = ap->AsInt64();
                    if (!iv.has_value() || !ValidatePortInt(*iv, p)) {
                      ports_valid = false;
                    }
                  }
                  parsed_ports.agent = p;
                }
                if (converse) {
                  int p = 8762;
                  if (const auto* cp = portsv->Get("converse")) {
                    auto iv = cp->AsInt64();
                    if (!iv.has_value() || !ValidatePortInt(*iv, p)) {
                      ports_valid = false;
                    }
                  }
                  parsed_ports.converse = p;
                }
                if (decisions) {
                  int p = 8763;
                  if (const auto* dp = portsv->Get("decisions")) {
                    auto iv = dp->AsInt64();
                    if (!iv.has_value() || !ValidatePortInt(*iv, p)) {
                      ports_valid = false;
                    }
                  }
                  parsed_ports.decisions = p;
                }
                if (ports_valid) {
                  topology_out =
                      SubsystemTopologyInfo{agent, converse, decisions, mode};
                  ports_out = parsed_ports;
                  return true;
                }
              }
            }
          }
        }
      }
    }
  }

  // Fallback to direct Python effective_config when setup_bridge.py is absent.
  const std::wstring subsystems_py =
      ctx.source_dir + L"\\services\\settings\\subsystems.py";
  if (::GetFileAttributesW(subsystems_py.c_str()) != INVALID_FILE_ATTRIBUTES &&
      !HasReparsePointAncestor(subsystems_py)) {
    std::string src_u8, data_u8, config_u8, ws_u8;
    if (!WideToUtf8(ctx.source_dir, src_u8) ||
        !WideToUtf8(ctx.data_dir, data_u8) ||
        !WideToUtf8(ctx.config_path, config_u8) ||
        !WideToUtf8(ctx.workspace_dir, ws_u8)) {
      return false;
    }
    std::string stdin_json = "{\"source\":";
    AppendJsonEscaped(src_u8, stdin_json);
    stdin_json += ",\"data\":";
    AppendJsonEscaped(data_u8, stdin_json);
    stdin_json += ",\"config\":";
    AppendJsonEscaped(config_u8, stdin_json);
    stdin_json += ",\"workspace\":";
    AppendJsonEscaped(ws_u8, stdin_json);
    stdin_json += "}";

    const std::wstring py_snippet =
        L"import json,sys;from pathlib import Path;"
        L"req=json.load(sys.stdin);"
        L"sys.path.insert(0,req['source']);"
        L"from services.settings.subsystems import effective_config;"
        L"from services.common.topology import SubsystemTopology;"
        L"from services.distribution.start_supervisor import required_service_ports;"
        L"cfg=json.loads(Path(req['config']).read_text(encoding='utf-8'));"
        L"eff=effective_config(cfg,Path(req['data']),Path(req['workspace']));"
        L"topo=SubsystemTopology.from_config(eff);"
        L"ports=required_service_ports(eff);"
        L"print(json.dumps({'ok':True,'topology':{'agent':topo.agent,'converse':topo.converse,'decisions':topo.decisions,'mode':topo.mode},'ports':ports}))";
    std::wstring cmd =
        L"\"" + py_exe + L"\" -I -X utf8 -c \"" + py_snippet + L"\"";
    std::string stdout_str;
    DWORD exit_code = 1;
    if (RunProcessStdinStdout(py_exe, cmd, ctx.source_dir, stdin_json, 5000,
                              stdout_str, exit_code) &&
        exit_code == 0) {
      JsonValue resp;
      if (ParseJsonStrict(stdout_str, resp)) {
        const JsonValue* okv = resp.Get("ok");
        const JsonValue* topov = resp.Get("topology");
        const JsonValue* portsv = resp.Get("ports");
        if (okv && okv->IsBool() && *okv->AsBool() && topov &&
            topov->IsObject() && portsv && portsv->IsObject()) {
          const auto* av = topov->Get("agent");
          const auto* cv = topov->Get("converse");
          const auto* dv = topov->Get("decisions");
          if (av && av->IsBool() && cv && cv->IsBool() && dv && dv->IsBool()) {
            bool agent = *av->AsBool();
            bool converse = *cv->AsBool();
            bool decisions = *dv->AsBool();
            std::string mode = ModeFromBooleans(agent, converse, decisions);
            if (!mode.empty()) {
              ServicePortsInfo parsed_ports;
              auto s_port =
                  portsv->Get("session") ? portsv->Get("session")->AsInt64()
                                         : std::nullopt;
              if (s_port.has_value() &&
                  ValidatePortInt(*s_port, parsed_ports.session)) {
                bool ports_valid = true;
                if (agent && portsv->Get("agent")) {
                  int p = 8761;
                  auto iv = portsv->Get("agent")->AsInt64();
                  if (!iv.has_value() || !ValidatePortInt(*iv, p)) {
                    ports_valid = false;
                  } else {
                    parsed_ports.agent = p;
                  }
                }
                if (converse && portsv->Get("converse")) {
                  int p = 8762;
                  auto iv = portsv->Get("converse")->AsInt64();
                  if (!iv.has_value() || !ValidatePortInt(*iv, p)) {
                    ports_valid = false;
                  } else {
                    parsed_ports.converse = p;
                  }
                }
                if (decisions && portsv->Get("decisions")) {
                  int p = 8763;
                  auto iv = portsv->Get("decisions")->AsInt64();
                  if (!iv.has_value() || !ValidatePortInt(*iv, p)) {
                    ports_valid = false;
                  } else {
                    parsed_ports.decisions = p;
                  }
                }
                if (ports_valid) {
                  topology_out =
                      SubsystemTopologyInfo{agent, converse, decisions, mode};
                  ports_out = parsed_ports;
                  return true;
                }
              }
            }
          }
        }
      }
    }
  }
  return false;
}

bool KinaiyaHostBridge::InspectInternal(InstallationInspection& out,
                                        ResolvedInstallContext& ctx) {
  out = InstallationInspection{};
  ctx = ResolvedInstallContext{};

  if (!ResolveKinaiyaRoot(ctx.kinaiya_root) ||
      !ResolveAppDataDir(ctx.app_dir)) {
    out.error = {"storage_unavailable",
                 "Unable to resolve local Kinaiya application directory."};
    return false;
  }

  // Read desktop-onboarding.json first (separate from PresentationPreferences).
  const std::wstring onboarding_path =
      ctx.app_dir + L"\\" + kDesktopOnboardingFileName;
  {
    JsonValue ob_json;
    ReadFileStatus ob_status = ReadFileStatus::kNotFound;
    if (ReadOwnerJsonFile(onboarding_path, kDesktopOnboardingMaxBytes, ob_json,
                          ob_status)) {
      const auto* sv = ob_json.Get("schema_version");
      const auto* cv = ob_json.Get("completed");
      if (sv && sv->AsInt64() == std::optional<int64_t>(1) && cv &&
          cv->IsBool() && *cv->AsBool()) {
        out.onboarding_completed = true;
      }
    }
  }

  if (HasReparsePointAncestor(ctx.kinaiya_root)) {
    out.error = {"unsafe_path",
                 "Kinaiya data path contains an unsafe reparse point."};
    return false;
  }

  const std::wstring root_marker =
      ctx.kinaiya_root + L"\\config\\install-root.json";
  std::wstring layout_file = ctx.kinaiya_root + L"\\install\\layout.json";

  ReadFileStatus marker_status = ReadFileStatus::kNotFound;
  JsonValue marker_json;
  if (ReadOwnerJsonFile(root_marker, kMaxMetadataBytes, marker_json,
                        marker_status)) {
    const JsonValue* iv = marker_json.Get("install");
    const std::string* install_str = iv ? iv->AsString() : nullptr;
    if (install_str == nullptr || install_str->empty() ||
        ContainsControlChars(*install_str) ||
        !Utf8ToWide(*install_str, ctx.install_dir) ||
        !IsAbsoluteWindowsPath(ctx.install_dir) ||
        HasReparsePointAncestor(ctx.install_dir)) {
      out.error = {"invalid_install_root",
                   "Install location marker is malformed or unsafe."};
      return false;
    }
    ctx.install_dir = NormalizeWinPath(ctx.install_dir);
    layout_file = ctx.install_dir + L"\\layout.json";
  } else if (marker_status != ReadFileStatus::kNotFound) {
    out.error = {"security_error",
                 "Install location marker failed owner-only security verification."};
    return false;
  }

  ReadFileStatus layout_status = ReadFileStatus::kNotFound;
  JsonValue layout_json;
  if (ReadOwnerJsonFile(layout_file, kMaxMetadataBytes, layout_json,
                        layout_status)) {
    const char* keys[] = {"install", "data", "config", "workspace", "cache",
                          "bin"};
    std::vector<std::wstring> paths;
    for (const char* k : keys) {
      const JsonValue* v = layout_json.Get(k);
      const std::string* s = v ? v->AsString() : nullptr;
      std::wstring w;
      if (s == nullptr || s->empty() || ContainsControlChars(*s) ||
          !Utf8ToWide(*s, w) || !IsAbsoluteWindowsPath(w) ||
          HasReparsePointAncestor(w)) {
        out.error = {"invalid_layout",
                     "Managed layout metadata is malformed or unsafe."};
        return false;
      }
      w = NormalizeWinPath(w);
      out.layout[k] = *s;
      paths.push_back(w);
    }
    // Note: layout.config is a file path (<config_dir>\config.json); its parent
    // must be disjoint from the other directory roots.
    std::wstring config_dir = paths[2];
    auto slash = config_dir.find_last_of(L'\\');
    if (slash != std::wstring::npos && slash > 2) {
      config_dir = config_dir.substr(0, slash);
    }
    std::vector<std::wstring> roots = {paths[0], paths[1], config_dir,
                                       paths[3], paths[4], paths[5]};
    for (size_t i = 0; i < roots.size(); ++i) {
      for (size_t j = i + 1; j < roots.size(); ++j) {
        if (IsPathSameOrUnder(roots[i], roots[j]) ||
            IsPathSameOrUnder(roots[j], roots[i])) {
          out.error = {"invalid_layout",
                       "Managed layout directories must be disjoint."};
          return false;
        }
      }
    }
    if (!ctx.install_dir.empty() && !SameWinPath(paths[0], ctx.install_dir)) {
      out.error = {"invalid_layout",
                   "Recorded install root does not match layout.json."};
      return false;
    }
    ctx.install_dir = paths[0];
    ctx.data_dir = paths[1];
    ctx.config_path = paths[2];
    ctx.workspace_dir = paths[3];
    ctx.cache_dir = paths[4];
    ctx.bin_dir = paths[5];
    ctx.has_layout = true;

    std::string install_root_u8, ws_u8;
    WideToUtf8(ctx.install_dir, install_root_u8);
    WideToUtf8(ctx.workspace_dir, ws_u8);
    out.install_root = install_root_u8;
    out.workspace = ws_u8;
  } else if (layout_status != ReadFileStatus::kNotFound) {
    out.error = {"security_error",
                 "Managed layout metadata failed owner-only security verification."};
    return false;
  } else {
    // Not installed yet.
    out.ok = true;
    out.installed = false;
    out.configured = false;
    return true;
  }

  // Inspect current.json + receipt.json
  const std::wstring current_path = ctx.install_dir + L"\\current.json";
  ReadFileStatus cur_status = ReadFileStatus::kNotFound;
  JsonValue cur_json;
  if (ReadOwnerJsonFile(current_path, kMaxMetadataBytes, cur_json, cur_status)) {
    const auto* sv = cur_json.Get("schema_version");
    const auto* gv = cur_json.Get("generation");
    const std::string* gen_str = gv ? gv->AsString() : nullptr;
    if (!sv || sv->AsInt64() != std::optional<int64_t>(1) ||
        gen_str == nullptr || !IsHexLower32(*gen_str)) {
      out.error = {"invalid_current", "Active generation pointer is invalid."};
      return false;
    }
    std::wstring gen_w;
    if (!Utf8ToWide(*gen_str, gen_w)) {
      out.error = {"invalid_current", "Active generation pointer is invalid."};
      return false;
    }
    const std::wstring gen_dir = ctx.install_dir + L"\\generations\\" + gen_w;
    if (HasReparsePointAncestor(gen_dir)) {
      out.error = {"unsafe_path",
                   "Active generation directory contains a reparse point."};
      return false;
    }
    DWORD gen_attrs = ::GetFileAttributesW(gen_dir.c_str());
    if (gen_attrs == INVALID_FILE_ATTRIBUTES ||
        (gen_attrs & FILE_ATTRIBUTE_DIRECTORY) == 0) {
      out.error = {"missing_generation",
                   "Active generation directory does not exist."};
      return false;
    }

    const std::wstring receipt_path = gen_dir + L"\\receipt.json";
    ReadFileStatus rec_status = ReadFileStatus::kNotFound;
    JsonValue rec_json;
    if (!ReadOwnerJsonFile(receipt_path, kMaxMetadataBytes, rec_json,
                           rec_status)) {
      out.error = {"invalid_receipt",
                   "Active generation receipt failed owner-only verification."};
      return false;
    }
    const auto* src_v = rec_json.Get("source");
    const std::string* src_str = src_v ? src_v->AsString() : nullptr;
    std::wstring src_rel_w;
    if (src_str == nullptr || src_str->empty() ||
        src_str->find("..") != std::string::npos ||
        !Utf8ToWide(*src_str, src_rel_w) || IsAbsoluteWindowsPath(src_rel_w)) {
      out.error = {"invalid_receipt",
                   "Generation receipt contains an invalid source path."};
      return false;
    }
    const std::wstring src_dir = NormalizeWinPath(gen_dir + L"\\" + src_rel_w);
    if (!IsPathSameOrUnder(src_dir, gen_dir) ||
        HasReparsePointAncestor(src_dir)) {
      out.error = {"invalid_receipt",
                   "Generation source path escapes its generation root."};
      return false;
    }

    if (const auto* setup_sha_v = rec_json.Get("setup_sha256")) {
      if (const auto* s = setup_sha_v->AsString()) {
        if (IsHex64(*s)) {
          ctx.setup_sha256 = AsciiLower(*s);
        }
      }
    }

    ctx.generation_id = gen_w;
    ctx.generation_dir = gen_dir;
    ctx.source_dir = src_dir;
    ctx.has_generation = true;
    out.generation = *gen_str;
    out.installed = true;
  } else if (cur_status != ReadFileStatus::kNotFound) {
    out.error = {"security_error",
                 "Active generation pointer failed owner-only security verification."};
    return false;
  }

  // Inspect config.json
  ReadFileStatus cfg_status = ReadFileStatus::kNotFound;
  JsonValue cfg_json;
  if (ReadOwnerJsonFile(ctx.config_path, kMaxMetadataBytes, cfg_json,
                        cfg_status)) {
    if (!cfg_json.IsObject()) {
      out.error = {"invalid_config", "Configuration file must be a JSON object."};
      return false;
    }
    if (!ParseTopologyFromConfig(cfg_json, out.topology)) {
      out.error = {"invalid_config",
                   "Subsystem topology configuration is invalid."};
      return false;
    }

    int session_port = 8760;
    int agent_port = 8761;
    int converse_port = 8762;
    int decisions_port = 8763;
    if (!ExtractPortFromConfig(cfg_json, "session", 8760, session_port) ||
        !ExtractPortFromConfig(cfg_json, "agent", 8761, agent_port) ||
        !ExtractPortFromConfig(cfg_json, "converse", 8762, converse_port) ||
        !ExtractPortFromConfig(cfg_json, "decisions", 8763, decisions_port)) {
      out.error = {"invalid_config",
                   "Configured service ports or loopback URLs are invalid."};
      return false;
    }

    out.ports.session = session_port;
    if (out.topology.agent) out.ports.agent = agent_port;
    if (out.topology.converse) out.ports.converse = converse_port;
    if (out.topology.decisions) out.ports.decisions = decisions_port;

    // Resolve effective topology & ports via effective_config / setup_bridge
    // (honoring SQLite core-subsystems.sqlite overrides over raw config.json).
    SubsystemTopologyInfo eff_topo;
    ServicePortsInfo eff_ports;
    if (ResolveEffectiveConfigViaPython(ctx, eff_topo, eff_ports)) {
      out.topology = eff_topo;
      out.ports = eff_ports;
    } else {
      const std::wstring sqlite_path =
          ctx.data_dir + L"\\core-subsystems.sqlite";
      if (::GetFileAttributesW(sqlite_path.c_str()) != INVALID_FILE_ATTRIBUTES) {
        out.error = {"effective_config_unavailable",
                     "Unable to resolve Core subsystem overrides."};
        return false;
      }
    }

    // Extract redacted provider metadata (NEVER secrets/api_key).
    if (const JsonValue* pv = cfg_json.Get("providers")) {
      if (const auto* pobj = pv->AsObject()) {
        for (const char* role : {"agent", "converse", "decisions"}) {
          auto it = pobj->find(role);
          if (it == pobj->end()) continue;
          const auto* rmap = it->second.AsObject();
          if (!rmap) continue;
          RedactedProviderInfo info;
          if (auto kv = it->second.Get("kind"); kv && kv->AsString()) {
            info.kind = *kv->AsString();
          } else if (auto av = it->second.Get("adapter"); av && av->AsString()) {
            info.kind = *av->AsString();
          }
          if (auto bv = it->second.Get("base_url"); bv && bv->AsString()) {
            info.base_url = RedactServiceUrl(*bv->AsString());
          } else if (auto ev = it->second.Get("endpoint"); ev && ev->AsString()) {
            info.base_url = RedactServiceUrl(*ev->AsString());
          }
          if (auto mv = it->second.Get("model"); mv && mv->AsString()) {
            info.model = *mv->AsString();
          }
          if (auto ac = it->second.Get("allow_cloud"); ac && ac->AsBool()) {
            info.allow_cloud = *ac->AsBool();
          }
          if (auto env_v = it->second.Get("api_key_env");
              env_v && env_v->AsString() && !env_v->AsString()->empty()) {
            info.credential_env = *env_v->AsString();
          } else if (auto cv = it->second.Get("credential_env");
                     cv && cv->AsString() && !cv->AsString()->empty()) {
            info.credential_env = *cv->AsString();
          }
          out.providers[role] = std::move(info);
        }
      }
    }

    ctx.has_config = true;
    out.configured = true;
  } else if (cfg_status != ReadFileStatus::kNotFound) {
    out.error = {"security_error",
                 "Configuration file failed owner-only security verification."};
    return false;
  }

  out.ok = true;
  return true;
}

bool KinaiyaHostBridge::ProbeServiceHealth(
    const std::string& service,
    int port,
    bool require_identity,
    std::string* service_reported_out) const {
  if (service_reported_out) service_reported_out->clear();
  if (port < 1 || port > 65535) return false;

  const wchar_t* path =
      (service == "decisions") ? L"/health/runtime" : L"/health";
  HttpResponse resp = WinHttpLoopbackRequest(
      L"127.0.0.1", static_cast<uint16_t>(port), false, L"GET", path, L"",
      nullptr, 500);
  if ((!resp.transport_ok || resp.status_code != 200) &&
      service == "decisions") {
    resp = WinHttpLoopbackRequest(L"127.0.0.1", static_cast<uint16_t>(port),
                                  false, L"GET", L"/health", L"", nullptr, 500);
  }
  if (!resp.transport_ok || resp.status_code != 200) return false;

  JsonValue payload;
  if (!ParseJsonStrict(resp.body, payload) || !payload.IsObject()) return false;
  const JsonValue* svc_v = payload.Get("service");
  const std::string* reported = svc_v ? svc_v->AsString() : nullptr;
  if (reported != nullptr && service_reported_out != nullptr) {
    *service_reported_out = *reported;
  }
  if (require_identity) {
    return reported != nullptr && *reported == service;
  }
  return reported == nullptr || *reported == service;
}

bool KinaiyaHostBridge::IsPortListening(int port) const {
  if (port < 1 || port > 65535) return false;
  EnsureWinsock();
  SOCKET s = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
  if (s == INVALID_SOCKET) return false;

  DWORD tv = 200;
  ::setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&tv),
               sizeof(tv));
  ::setsockopt(s, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char*>(&tv),
               sizeof(tv));

  sockaddr_in addr{};
  addr.sin_family = AF_INET;
  addr.sin_port = ::htons(static_cast<u_short>(port));
  ::inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);

  int rc = ::connect(s, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr));
  ::closesocket(s);
  return rc == 0;
}

InstallationInspection KinaiyaHostBridge::InspectInstallation() {
  std::lock_guard<std::mutex> lock(mu_);
  InstallationInspection out;
  ResolvedInstallContext ctx;
  InspectInternal(out, ctx);
  return out;
}

LocalHostStatus KinaiyaHostBridge::GetLocalHostStatus() {
  std::lock_guard<std::mutex> lock(mu_);
  LocalHostStatus status;
  status.last_error = last_error_;

  InstallationInspection insp;
  ResolvedInstallContext ctx;
  if (!InspectInternal(insp, ctx) || !insp.configured) {
    status.ports_ready["session"] = false;
    return status;
  }

  bool child_alive = false;
  if (owned_by_desktop_ && child_process_ != nullptr) {
    if (::WaitForSingleObject(child_process_, 0) == WAIT_TIMEOUT) {
      child_alive = true;
    } else {
      StopLocalHostLocked();
    }
  }

  std::vector<std::pair<std::string, int>> targets = {
      {"session", insp.ports.session}};
  if (insp.ports.agent.has_value()) {
    targets.emplace_back("agent", *insp.ports.agent);
  }
  if (insp.ports.converse.has_value()) {
    targets.emplace_back("converse", *insp.ports.converse);
  }
  if (insp.ports.decisions.has_value()) {
    targets.emplace_back("decisions", *insp.ports.decisions);
  }

  bool all_ready = true;
  for (const auto& t : targets) {
    bool ready = ProbeServiceHealth(t.first, t.second, true);
    status.ports_ready[t.first] = ready;
    if (!ready) all_ready = false;
  }

  if (child_alive && all_ready) {
    status.running = true;
    status.owned_by_desktop = true;
    status.external_owner = false;
  } else if (!child_alive && all_ready) {
    status.running = true;
    status.owned_by_desktop = false;
    status.external_owner = true;
  } else {
    status.running = false;
    status.owned_by_desktop = child_alive;
    status.external_owner = false;
  }
  return status;
}

StartLocalHostResult KinaiyaHostBridge::StartLocalHost(int timeout_ms) {
  std::lock_guard<std::mutex> lock(mu_);
  StartLocalHostResult result;
  if (timeout_ms < 100) timeout_ms = 100;
  if (timeout_ms > 120000) timeout_ms = 120000;

  InstallationInspection insp;
  ResolvedInstallContext ctx;
  if (!InspectInternal(insp, ctx)) {
    result.error = insp.error;
    last_error_ = insp.error.message;
    return result;
  }
  if (!insp.installed || !insp.configured) {
    result.error = {"not_configured",
                    "Kinaiya installation or configuration is incomplete."};
    last_error_ = result.error.message;
    return result;
  }

  std::vector<std::pair<std::string, int>> targets = {
      {"session", insp.ports.session}};
  if (insp.ports.agent.has_value()) {
    targets.emplace_back("agent", *insp.ports.agent);
  }
  if (insp.ports.converse.has_value()) {
    targets.emplace_back("converse", *insp.ports.converse);
  }
  if (insp.ports.decisions.has_value()) {
    targets.emplace_back("decisions", *insp.ports.decisions);
  }

  auto build_ports_map = [&]() {
    std::map<std::string, int> m;
    for (const auto& t : targets) m[t.first] = t.second;
    return m;
  };

  // 1. Check if we already own a live child and all services are healthy.
  if (owned_by_desktop_ && child_process_ != nullptr) {
    if (::WaitForSingleObject(child_process_, 0) == WAIT_TIMEOUT) {
      bool all_ready = true;
      for (const auto& t : targets) {
        if (!ProbeServiceHealth(t.first, t.second, true)) {
          all_ready = false;
          break;
        }
      }
      if (all_ready) {
        result.ok = true;
        result.running = true;
        result.owned_by_desktop = true;
        result.external_owner = false;
        result.ports = build_ports_map();
        last_error_.reset();
        return result;
      }
    }
    StopLocalHostLocked();
  }

  // 2. Check running-start.json or already-healthy Kinaiya services to attach
  // read-only (external_owner: true) without spawning duplicates.
  bool attach_external = false;
  const std::wstring running_state_path = ctx.data_dir + L"\\running-start.json";
  ReadFileStatus rs_status = ReadFileStatus::kNotFound;
  JsonValue rs_json;
  if (ReadOwnerJsonFile(running_state_path, kMaxMetadataBytes, rs_json,
                        rs_status)) {
    const auto* inst_v = rs_json.Get("install");
    const auto* data_v = rs_json.Get("data");
    std::wstring rs_inst, rs_data;
    if (inst_v && inst_v->AsString() && data_v && data_v->AsString() &&
        Utf8ToWide(*inst_v->AsString(), rs_inst) &&
        Utf8ToWide(*data_v->AsString(), rs_data) &&
        SameWinPath(rs_inst, ctx.install_dir) &&
        SameWinPath(rs_data, ctx.data_dir)) {
      bool all_ready = true;
      for (const auto& t : targets) {
        if (!ProbeServiceHealth(t.first, t.second, true)) {
          all_ready = false;
          break;
        }
      }
      if (all_ready) attach_external = true;
    }
  }
  if (!attach_external) {
    bool all_ready = true;
    for (const auto& t : targets) {
      if (!ProbeServiceHealth(t.first, t.second, true)) {
        all_ready = false;
        break;
      }
    }
    if (all_ready) attach_external = true;
  }

  if (attach_external) {
    owned_by_desktop_ = false;
    external_owner_ = true;
    last_ports_ = insp.ports;
    last_topology_ = insp.topology;
    last_error_.reset();
    result.ok = true;
    result.running = true;
    result.owned_by_desktop = false;
    result.external_owner = true;
    result.ports = build_ports_map();
    return result;
  }

  // 3. Refuse if any required port is occupied by an unrelated listener.
  for (const auto& t : targets) {
    if (IsPortListening(t.second) && !ProbeServiceHealth(t.first, t.second, true)) {
      result.error = {"host_start_failed",
                      "Port conflict on 127.0.0.1:" + std::to_string(t.second) +
                          " (" + t.first + "): an unrelated process is already listening."};
      last_error_ = result.error.message;
      return result;
    }
  }

  // 4. Spawn <gen>\runtime\Scripts\python.exe -X utf8 -m services.launcher ...
  const std::wstring py_exe =
      ctx.generation_dir + L"\\runtime\\Scripts\\python.exe";
  const std::wstring launcher_py = ctx.source_dir + L"\\services\\launcher.py";
  if (WideLower(py_exe).find(L"windowsapps") != std::wstring::npos ||
      HasReparsePointAncestor(py_exe) ||
      ::GetFileAttributesW(py_exe.c_str()) == INVALID_FILE_ATTRIBUTES ||
      HasReparsePointAncestor(launcher_py) ||
      ::GetFileAttributesW(launcher_py.c_str()) == INVALID_FILE_ATTRIBUTES) {
    result.error = {"host_start_failed",
                    "Staged Python runtime or launcher script is missing or unsafe."};
    last_error_ = result.error.message;
    return result;
  }

  std::wstring mode_w;
  if (!Utf8ToWide(insp.topology.mode, mode_w)) {
    result.error = {"host_start_failed", "Invalid subsystem mode."};
    last_error_ = result.error.message;
    return result;
  }

  std::wstring cmd = L"\"" + py_exe + L"\" -X utf8 -m services.launcher"
                     L" --data-dir \"" + ctx.data_dir + L"\""
                     L" --config \"" + ctx.config_path + L"\""
                     L" --workspace \"" + ctx.workspace_dir + L"\""
                     L" serve host --startup-subsystem-mode " + mode_w;

  HANDLE job = ::CreateJobObjectW(nullptr, nullptr);
  if (job == nullptr) {
    result.error = {"host_start_failed", "Failed to create Windows Job Object."};
    last_error_ = result.error.message;
    return result;
  }
  JOBOBJECT_EXTENDED_LIMIT_INFORMATION jeli{};
  jeli.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
  if (!::SetInformationJobObject(job, JobObjectExtendedLimitInformation, &jeli,
                                 sizeof(jeli))) {
    ::CloseHandle(job);
    result.error = {"host_start_failed",
                    "Failed to configure Windows Job Object kill-on-close."};
    last_error_ = result.error.message;
    return result;
  }

  std::vector<wchar_t> env_block = BuildChildEnvironmentBlock(
      {{L"KINAIYA_INSTALL_ROOT", ctx.install_dir},
       {L"PYTHONPATH", ctx.source_dir}});

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  PROCESS_INFORMATION pi{};
  std::wstring mutable_cmd = cmd;
  BOOL created = ::CreateProcessW(
      py_exe.c_str(), mutable_cmd.data(), nullptr, nullptr, FALSE,
      CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED |
          CREATE_UNICODE_ENVIRONMENT,
      env_block.data(), ctx.source_dir.c_str(), &si, &pi);
  if (!created) {
    ::CloseHandle(job);
    result.error = {"host_start_failed",
                    "Failed to launch local Kinaiya host process."};
    last_error_ = result.error.message;
    return result;
  }

  if (!::AssignProcessToJobObject(job, pi.hProcess)) {
    ::TerminateProcess(pi.hProcess, 1);
    ::CloseHandle(pi.hThread);
    ::CloseHandle(pi.hProcess);
    ::CloseHandle(job);
    result.error = {"host_start_failed",
                    "Failed to assign local host process to SupervisorJob."};
    last_error_ = result.error.message;
    return result;
  }

  job_handle_ = job;
  child_process_ = pi.hProcess;
  child_pid_ = pi.dwProcessId;
  owned_by_desktop_ = true;
  external_owner_ = false;
  last_ports_ = insp.ports;
  last_topology_ = insp.topology;

  ::ResumeThread(pi.hThread);
  ::CloseHandle(pi.hThread);

  const auto deadline = std::chrono::steady_clock::now() +
                        std::chrono::milliseconds(timeout_ms);
  const DWORD poll_ms =
      std::max<DWORD>(20, std::min<DWORD>(500, options_.health_poll_interval_ms));

  while (true) {
    if (::WaitForSingleObject(child_process_, 0) != WAIT_TIMEOUT) {
      StopLocalHostLocked();
      result.error = {"host_start_failed",
                      "Local host process exited unexpectedly before becoming ready."};
      last_error_ = result.error.message;
      return result;
    }

    bool all_ready = true;
    for (const auto& t : targets) {
      if (!ProbeServiceHealth(t.first, t.second, false)) {
        all_ready = false;
        break;
      }
    }
    if (all_ready) {
      last_error_.reset();
      result.ok = true;
      result.running = true;
      result.owned_by_desktop = true;
      result.external_owner = false;
      result.ports = build_ports_map();
      return result;
    }

    if (std::chrono::steady_clock::now() >= deadline) {
      StopLocalHostLocked();
      result.error = {"host_start_failed",
                      "Timed out waiting for local Kinaiya host services to become ready."};
      last_error_ = result.error.message;
      return result;
    }

    std::this_thread::sleep_for(std::chrono::milliseconds(poll_ms));
  }
}

bool KinaiyaHostBridge::StopLocalHostLocked() {
  if (external_owner_ && !owned_by_desktop_) {
    external_owner_ = false;
    return true;
  }
  if (owned_by_desktop_) {
    if (child_process_ != nullptr && child_pid_ != 0) {
      if (::WaitForSingleObject(child_process_, 0) == WAIT_TIMEOUT) {
        if (::GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, child_pid_)) {
          ::WaitForSingleObject(child_process_,
                                options_.graceful_stop_timeout_ms);
        }
      }
    }
    if (job_handle_ != nullptr) {
      ::TerminateJobObject(job_handle_, 1);
      if (child_process_ != nullptr) {
        ::WaitForSingleObject(child_process_, 2000);
      }
      ::CloseHandle(job_handle_);
      job_handle_ = nullptr;
    }
    if (child_process_ != nullptr) {
      ::CloseHandle(child_process_);
      child_process_ = nullptr;
    }
    child_pid_ = 0;
    owned_by_desktop_ = false;
  }
  external_owner_ = false;
  return true;
}

bool KinaiyaHostBridge::StopLocalHost() {
  std::lock_guard<std::mutex> lock(mu_);
  return StopLocalHostLocked();
}

bool KinaiyaHostBridge::IssuePairingCodeInternal(
    const std::string& session_url,
    const std::wstring& data_dir,
    std::string& pairing_code_out,
    int64_t& expires_at_out,
    HostBridgeError& err_out) const {
  pairing_code_out.clear();
  expires_at_out = 0;
  err_out = HostBridgeError{};

  // 1. Validate session_url is strictly loopback before touching owner token.
  std::wstring sess_host;
  uint16_t sess_port = 0;
  bool sess_https = false;
  std::string sess_base_path;
  if (!IsLoopbackServiceUrl(session_url, sess_host, sess_port, sess_https,
                            sess_base_path)) {
    err_out = {"invalid_session_url",
               "Local desktop pairing requires a strictly loopback Session URL."};
    return false;
  }

  // 2. Verify GET /health reports service == "session" BEFORE sending owner bearer.
  std::string reported_service;
  if (!ProbeServiceHealth("session", sess_port, true, &reported_service) ||
      reported_service != "session") {
    err_out = {"session_unavailable",
               "Local Session service health identity could not be verified."};
    return false;
  }

  // 3. Read master owner token from verified owner-only service-tokens.json.
  const std::wstring tokens_path = data_dir + L"\\service-tokens.json";
  if (HasReparsePointAncestor(tokens_path)) {
    err_out = {"security_error",
               "Service token store contains an unsafe reparse point."};
    return false;
  }
  std::vector<uint8_t> tok_bytes;
  ReadFileStatus tok_status =
      ReadOwnerOnlyBytes(tokens_path, kMaxTokensFileBytes, tok_bytes);
  if (tok_status != ReadFileStatus::kOk) {
    ScrubByteVector(tok_bytes);
    err_out = {"tokens_unavailable",
               "Private service-tokens.json is missing or failed owner-only security check."};
    return false;
  }

  ScopedSecretString owner_token;
  {
    JsonValue tok_json;
    std::string_view raw_sv(reinterpret_cast<const char*>(tok_bytes.data()),
                            tok_bytes.size());
    bool parsed = ParseJsonStrict(raw_sv, tok_json);
    ScrubByteVector(tok_bytes);
    if (!parsed || !tok_json.IsObject()) {
      err_out = {"tokens_invalid", "Malformed service-tokens.json."};
      return false;
    }
    const JsonValue* ov = tok_json.Get("owner");
    const std::string* owner_str = ov ? ov->AsString() : nullptr;
    if (owner_str == nullptr || owner_str->size() < 24) {
      err_out = {"tokens_invalid",
                 "Owner credential in service-tokens.json is missing or invalid."};
      return false;
    }
    for (unsigned char c : *owner_str) {
      if (c <= 32 || c == 127) {
        err_out = {"tokens_invalid",
                   "Owner credential contains invalid characters."};
        return false;
      }
    }
    owner_token = ScopedSecretString(*owner_str);
  }

  // 4. POST /v1/owner/pairings with {} body + Authorization: Bearer <owner>.
  ScopedSecretString bearer_utf8("Bearer " + owner_token.Get());
  ScopedSecretWString auth_hdr_w;
  std::wstring owner_hdr_wide;
  if (!Utf8ToWide(bearer_utf8.Get(), owner_hdr_wide)) {
    bearer_utf8.Clear();
    owner_token.Clear();
    err_out = {"pairing_failed", "Failed to encode authorization header."};
    return false;
  }
  auth_hdr_w.Mutable() =
      L"Content-Type: application/json\r\nAuthorization: " + owner_hdr_wide;
  if (!owner_hdr_wide.empty()) {
    ::SecureZeroMemory(owner_hdr_wide.data(),
                       owner_hdr_wide.size() * sizeof(wchar_t));
    owner_hdr_wide.clear();
  }
  bearer_utf8.Clear();
  owner_token.Clear();

  const std::string empty_json = "{}";
  std::wstring req_path = L"/v1/owner/pairings";
  if (!sess_base_path.empty()) {
    std::wstring bp_w;
    if (Utf8ToWide(sess_base_path, bp_w)) req_path = bp_w + req_path;
  }
  HttpResponse pair_resp = WinHttpLoopbackRequest(
      sess_host, sess_port, sess_https, L"POST", req_path, auth_hdr_w.Get(),
      &empty_json, 10000);
  auth_hdr_w.Clear();

  if (!pair_resp.transport_ok || pair_resp.status_code != 200) {
    ScrubString(pair_resp.body);
    err_out = {"pairing_failed",
               "Session service refused local pairing code issuance."};
    return false;
  }
  JsonValue pair_json;
  bool ok_json = ParseJsonStrict(pair_resp.body, pair_json);
  ScrubString(pair_resp.body);
  if (!ok_json || !pair_json.IsObject()) {
    err_out = {"pairing_failed", "Invalid pairing issuance response."};
    return false;
  }
  const JsonValue* cv = pair_json.Get("pairing_code");
  const std::string* code_str = cv ? cv->AsString() : nullptr;
  if (code_str == nullptr || code_str->empty()) {
    err_out = {"pairing_failed",
               "Pairing response did not contain a pairing_code."};
    return false;
  }
  if (const JsonValue* ev = pair_json.Get("expires_at")) {
    if (auto exp_i = ev->AsInt64()) {
      expires_at_out = *exp_i;
    }
  }
  pairing_code_out = *code_str;
  return true;
}

IssueOwnerPairingCodeResult KinaiyaHostBridge::IssueOwnerPairingCode() {
  std::lock_guard<std::mutex> lock(mu_);
  IssueOwnerPairingCodeResult result;

  InstallationInspection insp;
  ResolvedInstallContext ctx;
  if (!InspectInternal(insp, ctx) || !ctx.has_layout) {
    result.error = insp.error.code.empty()
                       ? HostBridgeError{"not_installed",
                                         "Kinaiya installation layout is unavailable."}
                       : insp.error;
    return result;
  }

  const std::string session_url =
      "http://127.0.0.1:" + std::to_string(insp.ports.session);
  std::string code;
  int64_t expires_at = 0;
  HostBridgeError err;
  if (!IssuePairingCodeInternal(session_url, ctx.data_dir, code, expires_at,
                                err)) {
    result.error = std::move(err);
    return result;
  }

  result.ok = true;
  result.pairing_code = std::move(code);
  result.expires_at = expires_at;
  result.session_url = session_url;
  return result;
}

PairLocalDesktopResult KinaiyaHostBridge::PairLocalDesktop() {
  std::lock_guard<std::mutex> lock(mu_);
  PairLocalDesktopResult result;

  InstallationInspection insp;
  ResolvedInstallContext ctx;
  if (!InspectInternal(insp, ctx) || !ctx.has_layout) {
    result.error = insp.error.code.empty()
                       ? HostBridgeError{"not_installed",
                                         "Kinaiya installation layout is unavailable."}
                       : insp.error;
    return result;
  }

  // Construct service URLs; always produce a valid non-empty converse_url
  // (matching SavedDevice.decode even when Converse is disabled).
  const std::string session_url =
      "http://127.0.0.1:" + std::to_string(insp.ports.session);
  const std::string agent_url =
      "http://127.0.0.1:" + std::to_string(insp.ports.agent.value_or(8761));
  const std::string converse_url =
      "http://127.0.0.1:" + std::to_string(insp.ports.converse.value_or(8762));
  const std::optional<std::string> decisions_url =
      insp.ports.decisions.has_value()
          ? std::optional<std::string>(
                "http://127.0.0.1:" + std::to_string(*insp.ports.decisions))
          : std::nullopt;

  std::wstring sess_host;
  uint16_t sess_port = 0;
  bool sess_https = false;
  std::string sess_base_path;
  if (!IsLoopbackServiceUrl(session_url, sess_host, sess_port, sess_https,
                            sess_base_path)) {
    result.error = {"invalid_session_url",
                    "Local desktop pairing requires a strictly loopback Session URL."};
    return result;
  }

  ScopedSecretString pairing_code;
  int64_t expires_at = 0;
  HostBridgeError err;
  if (!IssuePairingCodeInternal(session_url, ctx.data_dir,
                                pairing_code.Mutable(), expires_at, err)) {
    result.error = std::move(err);
    return result;
  }

  // 5. POST /v1/owner/pairings/redeem with NO Authorization header.
  ScopedSecretString refresh_token;
  std::string device_id;
  {
    ScopedSecretString redeem_body;
    redeem_body.Mutable() = "{\"code\":";
    AppendJsonEscaped(pairing_code.Get(), redeem_body.Mutable());
    redeem_body.Mutable() += ",\"device_name\":\"Windows desktop\"}";
    pairing_code.Clear();

    std::wstring req_path = L"/v1/owner/pairings/redeem";
    if (!sess_base_path.empty()) {
      std::wstring bp_w;
      if (Utf8ToWide(sess_base_path, bp_w)) req_path = bp_w + req_path;
    }
    HttpResponse redeem_resp = WinHttpLoopbackRequest(
        sess_host, sess_port, sess_https, L"POST", req_path,
        L"Content-Type: application/json", &redeem_body.Get(), 10000);
    redeem_body.Clear();

    if (!redeem_resp.transport_ok || redeem_resp.status_code != 200) {
      ScrubString(redeem_resp.body);
      result.error = {"pairing_failed",
                      "Session service refused pairing code redemption."};
      return result;
    }
    JsonValue redeem_json;
    bool ok_json = ParseJsonStrict(redeem_resp.body, redeem_json);
    ScrubString(redeem_resp.body);
    if (!ok_json || !redeem_json.IsObject()) {
      result.error = {"pairing_failed", "Invalid pairing redemption response."};
      return result;
    }
    const auto* rtv = redeem_json.Get("refresh_token");
    const auto* didv = redeem_json.Get("device_id");
    const std::string* rt_str = rtv ? rtv->AsString() : nullptr;
    const std::string* did_str = didv ? didv->AsString() : nullptr;
    if (rt_str == nullptr || rt_str->empty() || did_str == nullptr ||
        did_str->empty()) {
      result.error = {"pairing_failed",
                      "Pairing redemption response missing refresh_token or device_id."};
      return result;
    }
    refresh_token = ScopedSecretString(*rt_str);
    device_id = *did_str;
  }

  // 6. Store DPAPI SavedDevice in KinaiyaDeviceCredentialStore.
  ScopedSecretString saved_payload;
  saved_payload.Mutable() = "{\"version\":1,\"session_url\":";
  AppendJsonEscaped(session_url, saved_payload.Mutable());
  saved_payload.Mutable() += ",\"agent_url\":";
  AppendJsonEscaped(agent_url, saved_payload.Mutable());
  saved_payload.Mutable() += ",\"converse_url\":";
  AppendJsonEscaped(converse_url, saved_payload.Mutable());
  saved_payload.Mutable() += ",\"decisions_url\":";
  if (decisions_url.has_value()) {
    AppendJsonEscaped(*decisions_url, saved_payload.Mutable());
  } else {
    saved_payload.Mutable() += "null";
  }
  saved_payload.Mutable() += ",\"credential\":";
  AppendJsonEscaped(refresh_token.Get(), saved_payload.Mutable());
  saved_payload.Mutable() += "}";
  refresh_token.Clear();

  KinaiyaDeviceCredentialStore cred_store(ctx.app_dir);
  bool stored = cred_store.Write(saved_payload.Get());
  saved_payload.Clear();
  if (!stored) {
    result.error = {"credential_unavailable",
                    "Failed to seal device credential with DPAPI."};
    return result;
  }

  result.ok = true;
  result.paired = true;
  result.device_id = std::move(device_id);
  result.session_url = session_url;
  result.agent_url = agent_url;
  result.converse_url = converse_url;
  result.decisions_url = decisions_url;
  return result;
}

CompleteOnboardingResult KinaiyaHostBridge::CompleteOnboarding(bool completed) {
  std::lock_guard<std::mutex> lock(mu_);
  CompleteOnboardingResult result;
  std::wstring app_dir;
  if (!ResolveAppDataDir(app_dir) || HasReparsePointAncestor(app_dir)) {
    result.error = {"storage_unavailable",
                    "Application data directory is unavailable or unsafe."};
    return result;
  }
  const std::wstring path = app_dir + L"\\" + kDesktopOnboardingFileName;
  const std::string payload = std::string("{\"schema_version\":1,\"completed\":") +
                              (completed ? "true}" : "false}");
  if (!AtomicWriteOwnerOnlyBytes(
          path, reinterpret_cast<const uint8_t*>(payload.data()),
          payload.size())) {
    result.error = {"storage_unavailable",
                    "Failed to write desktop-onboarding.json securely."};
    return result;
  }
  JsonValue verify_json;
  ReadFileStatus st = ReadFileStatus::kNotFound;
  if (!ReadOwnerJsonFile(path, kDesktopOnboardingMaxBytes, verify_json, st)) {
    result.error = {"storage_unavailable",
                    "Failed to verify desktop-onboarding.json after write."};
    return result;
  }
  const auto* cv = verify_json.Get("completed");
  if (!cv || !cv->IsBool() || *cv->AsBool() != completed) {
    result.error = {"storage_unavailable",
                    "Onboarding state verification mismatch."};
    return result;
  }
  result.ok = true;
  result.completed = completed;
  return result;
}

LaunchSetupWizardResult KinaiyaHostBridge::LaunchSetupWizard(
    const std::string& mode,
    const std::string& section) {
  std::lock_guard<std::mutex> lock(mu_);
  LaunchSetupWizardResult result;

  if (mode != "wizard" && mode != "maintenance" && mode != "update" &&
      mode != "uninstall") {
    result.error = {"invalid_argument", "Unsupported setup launch mode."};
    return result;
  }
  if (!section.empty() && section != "workspace" && section != "model" &&
      section != "converse" && section != "services") {
    result.error = {"invalid_argument", "Unsupported setup section."};
    return result;
  }

  InstallationInspection insp;
  ResolvedInstallContext ctx;
  if (!InspectInternal(insp, ctx) || !ctx.has_layout || !ctx.has_generation) {
    result.error = {"setup_unavailable",
                    "Installed Kinaiya generation metadata is unavailable."};
    return result;
  }
  if (ctx.setup_sha256.empty()) {
    result.error = {"setup_unverified",
                    "Active generation receipt does not declare setup_sha256."};
    return result;
  }

  const std::wstring setup_exe = ctx.install_dir + L"\\kinaiya-setup.exe";
  if (HasReparsePointAncestor(setup_exe)) {
    result.error = {"security_error",
                    "Setup executable path contains an unsafe reparse point."};
    return result;
  }

  HANDLE fh = ::CreateFileW(
      setup_exe.c_str(), GENERIC_READ | READ_CONTROL,
      FILE_SHARE_READ | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING,
      FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (fh == INVALID_HANDLE_VALUE) {
    result.error = {"setup_unavailable",
                    "kinaiya-setup.exe was not found in the install directory."};
    return result;
  }

  if (!VerifyHandleOwnerOnly(fh, false)) {
    ::CloseHandle(fh);
    result.error = {"security_error",
                    "kinaiya-setup.exe failed owner-only security verification."};
    return result;
  }

  std::string actual_sha256;
  bool hashed = ComputeFileSha256Hex(fh, actual_sha256);
  ::CloseHandle(fh);
  if (!hashed || actual_sha256 != ctx.setup_sha256) {
    result.error = {"setup_unverified",
                    "kinaiya-setup.exe SHA-256 does not match receipt.json."};
    return result;
  }

  std::wstring cmd = L"\"" + setup_exe + L"\"";
  if (mode == "wizard") {
    cmd += L" --wizard";
  } else if (mode == "update") {
    cmd += L" --update";
  } else if (mode == "uninstall") {
    cmd += L" --uninstall-ui";
  }
  if (!section.empty()) {
    std::wstring sec_w;
    if (!Utf8ToWide(section, sec_w)) {
      result.error = {"invalid_argument", "Invalid setup section encoding."};
      return result;
    }
    cmd += L" --reconfigure " + sec_w;
  }

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  PROCESS_INFORMATION pi{};
  std::wstring mutable_cmd = cmd;
  if (!::CreateProcessW(setup_exe.c_str(), mutable_cmd.data(), nullptr, nullptr,
                        FALSE, CREATE_NEW_PROCESS_GROUP, nullptr,
                        ctx.install_dir.c_str(), &si, &pi)) {
    result.error = {"launch_failed", "Failed to launch kinaiya-setup.exe."};
    return result;
  }
  ::CloseHandle(pi.hThread);
  ::CloseHandle(pi.hProcess);

  result.ok = true;
  result.launched = true;
  return result;
}

}  // namespace kinaiya::win

#include "kinaiya_distribution.h"

#include "kinaiya_win_security.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <shellapi.h>

#include <cstdint>

namespace kinaiya::win {

namespace {

constexpr std::string_view kReleaseTagPrefix =
    "https://github.com/rgoza1996/Kinaiya/releases/tag/";

bool ParseCanonicalUintSegment(std::string_view s, size_t& pos) {
  if (pos >= s.size()) return false;
  char first = s[pos];
  if (first < '0' || first > '9') return false;
  ++pos;
  if (first == '0') {
    // Leading zeros are disallowed (e.g. v01.0.0).
    return pos >= s.size() || s[pos] < '0' || s[pos] > '9';
  }
  while (pos < s.size() && s[pos] >= '0' && s[pos] <= '9') {
    ++pos;
  }
  return true;
}

bool IsValidStableTag(std::string_view tag) {
  if (tag.size() < 6 || tag[0] != 'v') return false;
  size_t pos = 1;
  if (!ParseCanonicalUintSegment(tag, pos)) return false;
  if (pos >= tag.size() || tag[pos] != '.') return false;
  ++pos;
  if (!ParseCanonicalUintSegment(tag, pos)) return false;
  if (pos >= tag.size() || tag[pos] != '.') return false;
  ++pos;
  if (!ParseCanonicalUintSegment(tag, pos)) return false;
  return pos == tag.size();
}

bool IsValidNightlyTag(std::string_view tag) {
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
  if (tag.size() - pos != 12) return false;
  for (size_t i = pos; i < tag.size(); ++i) {
    char c = tag[i];
    bool lower_hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
    if (!lower_hex) return false;
  }
  return true;
}

}  // namespace

bool IsOfficialReleaseUrl(std::string_view url) {
  if (url.size() <= kReleaseTagPrefix.size() || url.size() > 256) {
    return false;
  }
  if (url.substr(0, kReleaseTagPrefix.size()) != kReleaseTagPrefix) {
    return false;
  }
  std::string_view tag = url.substr(kReleaseTagPrefix.size());
  return IsValidStableTag(tag) || IsValidNightlyTag(tag);
}

bool OpenOfficialReleaseUrl(std::string_view url) {
  if (!IsOfficialReleaseUrl(url)) return false;
  std::wstring wide_url;
  if (!Utf8ToWide(url, wide_url)) return false;
  HINSTANCE result = ::ShellExecuteW(
      nullptr, L"open", wide_url.c_str(), nullptr, nullptr, SW_SHOWNORMAL);
  return reinterpret_cast<intptr_t>(result) > 32;
}

}  // namespace kinaiya::win

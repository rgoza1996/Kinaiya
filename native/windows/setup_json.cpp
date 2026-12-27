#include "setup_json.h"

#include "kinaiya_win_security.h"

#include <cerrno>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <limits>
#include <unordered_set>

namespace kinaiya::setup {

namespace {

void AppendUtf8Codepoint(uint32_t cp, std::string& out) {
  if (cp <= 0x7Fu) {
    out.push_back(static_cast<char>(cp));
  } else if (cp <= 0x7FFu) {
    out.push_back(static_cast<char>(0xC0u | (cp >> 6)));
    out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
  } else if (cp <= 0xFFFFu) {
    out.push_back(static_cast<char>(0xE0u | (cp >> 12)));
    out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
    out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
  } else {
    out.push_back(static_cast<char>(0xF0u | (cp >> 18)));
    out.push_back(static_cast<char>(0x80u | ((cp >> 12) & 0x3Fu)));
    out.push_back(static_cast<char>(0x80u | ((cp >> 6) & 0x3Fu)));
    out.push_back(static_cast<char>(0x80u | (cp & 0x3Fu)));
  }
}

void EscapeJsonString(std::string_view s, std::string& out) {
  out.push_back('"');
  for (unsigned char c : s) {
    switch (c) {
      case '"':
        out += "\\\"";
        break;
      case '\\':
        out += "\\\\";
        break;
      case '\b':
        out += "\\b";
        break;
      case '\f':
        out += "\\f";
        break;
      case '\n':
        out += "\\n";
        break;
      case '\r':
        out += "\\r";
        break;
      case '\t':
        out += "\\t";
        break;
      default:
        if (c < 0x20) {
          char buf[7];
          std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned int>(c));
          out += buf;
        } else {
          out.push_back(static_cast<char>(c));
        }
        break;
    }
  }
  out.push_back('"');
}

class Parser {
 public:
  Parser(std::string_view input, size_t max_depth)
      : s_(input), max_depth_(max_depth) {}

  bool Parse(JsonValue& out, std::string& err) {
    SkipWs();
    if (!ParseValue(out, 0, err)) return false;
    SkipWs();
    if (pos_ != s_.size()) {
      err = "Trailing characters after JSON value";
      return false;
    }
    return true;
  }

 private:
  void SkipWs() {
    while (pos_ < s_.size()) {
      char c = s_[pos_];
      if (c == ' ' || c == '\t' || c == '\r' || c == '\n') {
        ++pos_;
      } else {
        break;
      }
    }
  }

  bool ParseHex4(uint32_t& val) {
    if (pos_ + 4 > s_.size()) return false;
    val = 0;
    for (size_t i = 0; i < 4; ++i) {
      char c = s_[pos_++];
      val <<= 4;
      if (c >= '0' && c <= '9') {
        val |= static_cast<uint32_t>(c - '0');
      } else if (c >= 'a' && c <= 'f') {
        val |= static_cast<uint32_t>(c - 'a' + 10);
      } else if (c >= 'A' && c <= 'F') {
        val |= static_cast<uint32_t>(c - 'A' + 10);
      } else {
        return false;
      }
    }
    return true;
  }

  bool ParseString(std::string& out, std::string& err) {
    if (pos_ >= s_.size() || s_[pos_] != '"') {
      err = "Expected string opening quote";
      return false;
    }
    ++pos_;
    out.clear();
    while (pos_ < s_.size()) {
      unsigned char c = static_cast<unsigned char>(s_[pos_++]);
      if (c == '"') {
        if (!kinaiya::win::IsValidStrictUtf8(out)) {
          err = "Decoded JSON string is not valid strict UTF-8";
          return false;
        }
        return true;
      }
      if (c < 0x20) {
        err = "Unescaped control character in JSON string";
        return false;
      }
      if (c != '\\') {
        out.push_back(static_cast<char>(c));
        continue;
      }
      if (pos_ >= s_.size()) {
        err = "Unterminated JSON escape sequence";
        return false;
      }
      char esc = s_[pos_++];
      switch (esc) {
        case '"':
          out.push_back('"');
          break;
        case '\\':
          out.push_back('\\');
          break;
        case '/':
          out.push_back('/');
          break;
        case 'b':
          out.push_back('\b');
          break;
        case 'f':
          out.push_back('\f');
          break;
        case 'n':
          out.push_back('\n');
          break;
        case 'r':
          out.push_back('\r');
          break;
        case 't':
          out.push_back('\t');
          break;
        case 'u': {
          uint32_t u1 = 0;
          if (!ParseHex4(u1)) {
            err = "Invalid \\uXXXX escape in JSON string";
            return false;
          }
          if (u1 >= 0xD800u && u1 <= 0xDBFFu) {
            if (pos_ + 2 > s_.size() || s_[pos_] != '\\' || s_[pos_ + 1] != 'u') {
              err = "Unpaired high surrogate in JSON string";
              return false;
            }
            pos_ += 2;
            uint32_t u2 = 0;
            if (!ParseHex4(u2) || u2 < 0xDC00u || u2 > 0xDFFFu) {
              err = "Invalid low surrogate in JSON string";
              return false;
            }
            uint32_t cp = 0x10000u + (((u1 - 0xD800u) << 10) | (u2 - 0xDC00u));
            AppendUtf8Codepoint(cp, out);
          } else if (u1 >= 0xDC00u && u1 <= 0xDFFFu) {
            err = "Lone low surrogate in JSON string";
            return false;
          } else {
            AppendUtf8Codepoint(u1, out);
          }
          break;
        }
        default:
          err = "Unsupported JSON escape sequence";
          return false;
      }
    }
    err = "Unterminated JSON string";
    return false;
  }

  bool ParseNumber(JsonValue& out, std::string& err) {
    const size_t start = pos_;
    if (s_[pos_] == '-') ++pos_;
    if (pos_ >= s_.size()) {
      err = "Invalid JSON number";
      return false;
    }
    if (s_[pos_] == '0') {
      ++pos_;
      if (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') {
        err = "Leading zeros disallowed in JSON number";
        return false;
      }
    } else if (s_[pos_] >= '1' && s_[pos_] <= '9') {
      while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') {
        ++pos_;
      }
    } else {
      err = "Invalid JSON number";
      return false;
    }

    bool is_float = false;
    if (pos_ < s_.size() && s_[pos_] == '.') {
      is_float = true;
      ++pos_;
      if (pos_ >= s_.size() || s_[pos_] < '0' || s_[pos_] > '9') {
        err = "Invalid fractional part in JSON number";
        return false;
      }
      while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') {
        ++pos_;
      }
    }
    if (pos_ < s_.size() && (s_[pos_] == 'e' || s_[pos_] == 'E')) {
      is_float = true;
      ++pos_;
      if (pos_ < s_.size() && (s_[pos_] == '+' || s_[pos_] == '-')) {
        ++pos_;
      }
      if (pos_ >= s_.size() || s_[pos_] < '0' || s_[pos_] > '9') {
        err = "Invalid exponent in JSON number";
        return false;
      }
      while (pos_ < s_.size() && s_[pos_] >= '0' && s_[pos_] <= '9') {
        ++pos_;
      }
    }

    std::string token(s_.substr(start, pos_ - start));
    if (!is_float) {
      errno = 0;
      char* end_ptr = nullptr;
      long long val = std::strtoll(token.c_str(), &end_ptr, 10);
      if (errno == 0 && end_ptr == token.c_str() + token.size()) {
        out = JsonValue::Int(static_cast<int64_t>(val));
        return true;
      }
    }
    errno = 0;
    char* end_ptr = nullptr;
    double dval = std::strtod(token.c_str(), &end_ptr);
    if (errno == ERANGE || end_ptr != token.c_str() + token.size() || !std::isfinite(dval)) {
      err = "JSON number out of finite double range";
      return false;
    }
    out = JsonValue::Double(dval);
    return true;
  }

  bool ParseValue(JsonValue& out, size_t depth, std::string& err) {
    if (depth > max_depth_) {
      err = "JSON nesting depth exceeds maximum";
      return false;
    }
    SkipWs();
    if (pos_ >= s_.size()) {
      err = "Unexpected end of JSON input";
      return false;
    }
    char c = s_[pos_];
    if (c == '"') {
      std::string str;
      if (!ParseString(str, err)) return false;
      out = JsonValue::String(std::move(str));
      return true;
    }
    if (c == '{') {
      if (depth + 1 > max_depth_) {
        err = "JSON nesting depth exceeds maximum";
        return false;
      }
      ++pos_;
      SkipWs();
      JsonValue::Object obj;
      if (pos_ < s_.size() && s_[pos_] == '}') {
        ++pos_;
        out = JsonValue::MakeObject(std::move(obj));
        return true;
      }
      std::unordered_set<std::string> seen_keys;
      while (true) {
        SkipWs();
        std::string key;
        if (!ParseString(key, err)) return false;
        if (!seen_keys.insert(key).second) {
          err = "Duplicate JSON key: " + key;
          return false;
        }
        SkipWs();
        if (pos_ >= s_.size() || s_[pos_] != ':') {
          err = "Expected ':' after JSON object key";
          return false;
        }
        ++pos_;
        JsonValue val;
        if (!ParseValue(val, depth + 1, err)) return false;
        obj.emplace_back(std::move(key), std::move(val));
        SkipWs();
        if (pos_ >= s_.size()) {
          err = "Unterminated JSON object";
          return false;
        }
        if (s_[pos_] == '}') {
          ++pos_;
          out = JsonValue::MakeObject(std::move(obj));
          return true;
        }
        if (s_[pos_] != ',') {
          err = "Expected ',' or '}' in JSON object";
          return false;
        }
        ++pos_;
      }
    }
    if (c == '[') {
      if (depth + 1 > max_depth_) {
        err = "JSON nesting depth exceeds maximum";
        return false;
      }
      ++pos_;
      SkipWs();
      JsonValue::Array arr;
      if (pos_ < s_.size() && s_[pos_] == ']') {
        ++pos_;
        out = JsonValue::MakeArray(std::move(arr));
        return true;
      }
      while (true) {
        JsonValue val;
        if (!ParseValue(val, depth + 1, err)) return false;
        arr.push_back(std::move(val));
        SkipWs();
        if (pos_ >= s_.size()) {
          err = "Unterminated JSON array";
          return false;
        }
        if (s_[pos_] == ']') {
          ++pos_;
          out = JsonValue::MakeArray(std::move(arr));
          return true;
        }
        if (s_[pos_] != ',') {
          err = "Expected ',' or ']' in JSON array";
          return false;
        }
        ++pos_;
      }
    }
    if (c == 't' && s_.substr(pos_, 4) == "true") {
      pos_ += 4;
      out = JsonValue::Bool(true);
      return true;
    }
    if (c == 'f' && s_.substr(pos_, 5) == "false") {
      pos_ += 5;
      out = JsonValue::Bool(false);
      return true;
    }
    if (c == 'n' && s_.substr(pos_, 4) == "null") {
      pos_ += 4;
      out = JsonValue::Null();
      return true;
    }
    if (c == '-' || (c >= '0' && c <= '9')) {
      return ParseNumber(out, err);
    }
    err = "Unexpected token in JSON input";
    return false;
  }

  std::string_view s_;
  size_t pos_ = 0;
  size_t max_depth_ = kMaxJsonDepth;
};

}  // namespace

const JsonValue* JsonValue::Find(std::string_view key) const {
  if (type_ != Type::kObject) return nullptr;
  for (const auto& kv : obj_val_) {
    if (kv.first == key) return &kv.second;
  }
  return nullptr;
}

JsonValue* JsonValue::FindMut(std::string_view key) {
  if (type_ != Type::kObject) return nullptr;
  for (auto& kv : obj_val_) {
    if (kv.first == key) return &kv.second;
  }
  return nullptr;
}

bool JsonValue::Set(std::string key, JsonValue value) {
  if (type_ != Type::kObject) return false;
  for (auto& kv : obj_val_) {
    if (kv.first == key) {
      kv.second = std::move(value);
      return true;
    }
  }
  obj_val_.emplace_back(std::move(key), std::move(value));
  return true;
}

bool JsonValue::Push(JsonValue value) {
  if (type_ != Type::kArray) return false;
  arr_val_.push_back(std::move(value));
  return true;
}

std::string JsonValue::GetString(std::string_view key,
                                 std::string_view fallback) const {
  const JsonValue* v = Find(key);
  if (v != nullptr && v->is_string()) return v->as_string();
  return std::string(fallback);
}

bool JsonValue::GetBool(std::string_view key, bool fallback) const {
  const JsonValue* v = Find(key);
  if (v != nullptr && v->is_bool()) return v->as_bool();
  return fallback;
}

int64_t JsonValue::GetInt(std::string_view key, int64_t fallback) const {
  const JsonValue* v = Find(key);
  if (v != nullptr && v->is_int()) return v->as_int();
  return fallback;
}

std::string JsonValue::Dump(int indent) const {
  std::string out;
  DumpImpl(out, indent, 0);
  return out;
}

void JsonValue::DumpImpl(std::string& out, int indent, int level) const {
  switch (type_) {
    case Type::kNull:
      out += "null";
      break;
    case Type::kBool:
      out += (bool_val_ ? "true" : "false");
      break;
    case Type::kInt:
      out += std::to_string(int_val_);
      break;
    case Type::kDouble: {
      char buf[64];
      std::snprintf(buf, sizeof(buf), "%.17g", double_val_);
      out += buf;
      break;
    }
    case Type::kString:
      EscapeJsonString(str_val_, out);
      break;
    case Type::kArray: {
      if (arr_val_.empty()) {
        out += "[]";
        break;
      }
      out.push_back('[');
      for (size_t i = 0; i < arr_val_.size(); ++i) {
        if (i > 0) out.push_back(',');
        if (indent >= 0) {
          out.push_back('\n');
          out.append(static_cast<size_t>((level + 1) * indent), ' ');
        }
        arr_val_[i].DumpImpl(out, indent, level + 1);
      }
      if (indent >= 0) {
        out.push_back('\n');
        out.append(static_cast<size_t>(level * indent), ' ');
      }
      out.push_back(']');
      break;
    }
    case Type::kObject: {
      if (obj_val_.empty()) {
        out += "{}";
        break;
      }
      out.push_back('{');
      for (size_t i = 0; i < obj_val_.size(); ++i) {
        if (i > 0) out.push_back(',');
        if (indent >= 0) {
          out.push_back('\n');
          out.append(static_cast<size_t>((level + 1) * indent), ' ');
        }
        EscapeJsonString(obj_val_[i].first, out);
        out.push_back(':');
        if (indent >= 0) out.push_back(' ');
        obj_val_[i].second.DumpImpl(out, indent, level + 1);
      }
      if (indent >= 0) {
        out.push_back('\n');
        out.append(static_cast<size_t>(level * indent), ' ');
      }
      out.push_back('}');
      break;
    }
  }
}

JsonParseResult ParseStrictJson(std::string_view input,
                                size_t max_bytes,
                                size_t max_depth) {
  JsonParseResult res;
  if (input.size() > max_bytes) {
    res.error = "JSON input exceeds size bound";
    return res;
  }
  if (!kinaiya::win::IsValidStrictUtf8(input)) {
    res.error = "JSON input is not valid strict UTF-8";
    return res;
  }
  Parser parser(input, max_depth);
  std::string err;
  JsonValue val;
  if (!parser.Parse(val, err)) {
    res.error = std::move(err);
    return res;
  }
  res.ok = true;
  res.value = std::move(val);
  return res;
}

}  // namespace kinaiya::setup

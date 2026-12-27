#ifndef KINAIYA_SETUP_JSON_H_
#define KINAIYA_SETUP_JSON_H_

#include <cstddef>
#include <cstdint>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace kinaiya::setup {

inline constexpr size_t kDefaultMaxJsonBytes = 1024u * 1024u;  // 1 MiB
inline constexpr size_t kMaxJsonDepth = 32u;

class JsonValue {
 public:
  enum class Type {
    kNull,
    kBool,
    kInt,
    kDouble,
    kString,
    kArray,
    kObject,
  };

  using Array = std::vector<JsonValue>;
  using Object = std::vector<std::pair<std::string, JsonValue>>;

  JsonValue() = default;
  static JsonValue Null() { return JsonValue(); }
  static JsonValue Bool(bool b) {
    JsonValue v;
    v.type_ = Type::kBool;
    v.bool_val_ = b;
    return v;
  }
  static JsonValue Int(int64_t n) {
    JsonValue v;
    v.type_ = Type::kInt;
    v.int_val_ = n;
    return v;
  }
  static JsonValue Double(double d) {
    JsonValue v;
    v.type_ = Type::kDouble;
    v.double_val_ = d;
    return v;
  }
  static JsonValue String(std::string s) {
    JsonValue v;
    v.type_ = Type::kString;
    v.str_val_ = std::move(s);
    return v;
  }
  static JsonValue MakeArray(Array arr = {}) {
    JsonValue v;
    v.type_ = Type::kArray;
    v.arr_val_ = std::move(arr);
    return v;
  }
  static JsonValue MakeObject(Object obj = {}) {
    JsonValue v;
    v.type_ = Type::kObject;
    v.obj_val_ = std::move(obj);
    return v;
  }

  Type type() const { return type_; }
  bool is_null() const { return type_ == Type::kNull; }
  bool is_bool() const { return type_ == Type::kBool; }
  bool is_int() const { return type_ == Type::kInt; }
  bool is_number() const { return type_ == Type::kInt || type_ == Type::kDouble; }
  bool is_string() const { return type_ == Type::kString; }
  bool is_array() const { return type_ == Type::kArray; }
  bool is_object() const { return type_ == Type::kObject; }

  bool as_bool(bool fallback = false) const {
    return type_ == Type::kBool ? bool_val_ : fallback;
  }
  int64_t as_int(int64_t fallback = 0) const {
    return type_ == Type::kInt ? int_val_ : fallback;
  }
  double as_double(double fallback = 0.0) const {
    if (type_ == Type::kDouble) return double_val_;
    if (type_ == Type::kInt) return static_cast<double>(int_val_);
    return fallback;
  }
  const std::string& as_string() const { return str_val_; }
  const Array& as_array() const { return arr_val_; }
  Array& as_array_mut() { return arr_val_; }
  const Object& as_object() const { return obj_val_; }
  Object& as_object_mut() { return obj_val_; }

  const JsonValue* Find(std::string_view key) const;
  JsonValue* FindMut(std::string_view key);
  bool Contains(std::string_view key) const { return Find(key) != nullptr; }

  // Sets or inserts a key on an object. Returns false if *this is not an object.
  bool Set(std::string key, JsonValue value);
  bool Push(JsonValue value);

  std::string GetString(std::string_view key, std::string_view fallback = "") const;
  bool GetBool(std::string_view key, bool fallback = false) const;
  int64_t GetInt(std::string_view key, int64_t fallback = 0) const;

  std::string Dump(int indent = -1) const;

 private:
  void DumpImpl(std::string& out, int indent, int level) const;

  Type type_ = Type::kNull;
  bool bool_val_ = false;
  int64_t int_val_ = 0;
  double double_val_ = 0.0;
  std::string str_val_;
  Array arr_val_;
  Object obj_val_;
};

struct JsonParseResult {
  bool ok = false;
  JsonValue value;
  std::string error;
};

JsonParseResult ParseStrictJson(std::string_view input,
                                size_t max_bytes = kDefaultMaxJsonBytes,
                                size_t max_depth = kMaxJsonDepth);

}  // namespace kinaiya::setup

#endif  // KINAIYA_SETUP_JSON_H_

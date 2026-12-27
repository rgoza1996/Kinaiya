#include "kinaiya_presentation_storage.h"

#include "kinaiya_win_security.h"

#include <vector>

namespace kinaiya::win {

KinaiyaPresentationStore::KinaiyaPresentationStore(
    std::wstring base_dir_override)
    : base_dir_override_(std::move(base_dir_override)) {}

bool KinaiyaPresentationStore::ResolvePath(std::wstring& path_out) const {
  std::wstring dir = base_dir_override_;
  if (dir.empty()) {
    if (!DefaultKinaiyaAppDataDir(dir)) return false;
  }
  while (!dir.empty() && (dir.back() == L'\\' || dir.back() == L'/')) {
    dir.pop_back();
  }
  if (dir.empty()) return false;
  path_out = dir + L"\\" + kPresentationFileName;
  return true;
}

std::wstring KinaiyaPresentationStore::SnapshotFilePath() const {
  std::wstring p;
  ResolvePath(p);
  return p;
}

PresentationReadResult KinaiyaPresentationStore::Read() const {
  std::wstring path;
  if (!ResolvePath(path)) return {PresentationStatus::kUnavailable, std::nullopt};

  std::vector<uint8_t> bytes;
  const ReadFileStatus rfs =
      ReadOwnerOnlyBytes(path, kPresentationMaxBytes, bytes);
  if (rfs == ReadFileStatus::kNotFound) {
    return {PresentationStatus::kOk, std::nullopt};
  }
  if (rfs == ReadFileStatus::kTooLarge) {
    return {PresentationStatus::kInvalid, std::nullopt};
  }
  if (rfs != ReadFileStatus::kOk) {
    return {PresentationStatus::kUnavailable, std::nullopt};
  }

  std::string text(reinterpret_cast<const char*>(bytes.data()), bytes.size());
  if (!IsValidStrictUtf8(text)) {
    return {PresentationStatus::kInvalid, std::nullopt};
  }
  return {PresentationStatus::kOk, std::move(text)};
}

PresentationStatus KinaiyaPresentationStore::Write(
    std::string_view snapshot) const {
  if (snapshot.size() > kPresentationMaxBytes || !IsValidStrictUtf8(snapshot)) {
    return PresentationStatus::kInvalid;
  }
  std::wstring path;
  if (!ResolvePath(path)) return PresentationStatus::kUnavailable;

  if (!AtomicWriteOwnerOnlyBytes(
          path, reinterpret_cast<const uint8_t*>(snapshot.data()),
          snapshot.size())) {
    return PresentationStatus::kUnavailable;
  }

  PresentationReadResult verify = Read();
  if (verify.status != PresentationStatus::kOk || !verify.snapshot.has_value() ||
      *verify.snapshot != snapshot) {
    return PresentationStatus::kUnavailable;
  }
  return PresentationStatus::kOk;
}

}  // namespace kinaiya::win

#ifndef KINAIYA_PRESENTATION_STORAGE_H_
#define KINAIYA_PRESENTATION_STORAGE_H_

#include <cstddef>
#include <optional>
#include <string>
#include <string_view>

namespace kinaiya::win {

inline constexpr size_t kPresentationMaxBytes = 13u * 1024u * 1024u;
inline constexpr wchar_t kPresentationFileName[] = L"presentation_snapshot.json";

enum class PresentationStatus {
  kOk,
  kInvalid,
  kUnavailable,
};

struct PresentationReadResult {
  PresentationStatus status = PresentationStatus::kUnavailable;
  std::optional<std::string> snapshot;
};

class KinaiyaPresentationStore {
 public:
  // Uses %LOCALAPPDATA%\Kinaiya\app when base_dir_override is empty.
  explicit KinaiyaPresentationStore(std::wstring base_dir_override = {});

  std::wstring SnapshotFilePath() const;

  PresentationReadResult Read() const;
  PresentationStatus Write(std::string_view snapshot) const;

 private:
  std::wstring base_dir_override_;
  bool ResolvePath(std::wstring& path_out) const;
};

}  // namespace kinaiya::win

#endif  // KINAIYA_PRESENTATION_STORAGE_H_

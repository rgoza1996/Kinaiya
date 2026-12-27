#ifndef KINAIYA_SETUP_ARCHIVE_H_
#define KINAIYA_SETUP_ARCHIVE_H_

#include <cstddef>
#include <cstdint>
#include <string>

namespace kinaiya::setup {

inline constexpr uint64_t kMaxArchiveBytes = 512ULL * 1024ULL * 1024ULL;        // 512 MiB
inline constexpr uint64_t kMaxSingleFileBytes = 64ULL * 1024ULL * 1024ULL;    // 64 MiB
inline constexpr size_t kMaxArchiveEntries = 20000u;
inline constexpr uint64_t kMaxGzipInflatedBytes =
    kMaxArchiveBytes + static_cast<uint64_t>(kMaxArchiveEntries) * 1024ULL + 10240ULL;

struct ArchiveExtractResult {
  bool ok = false;
  std::wstring source_root;
  size_t entry_count = 0;
  uint64_t total_file_bytes = 0;
  uint64_t total_inflated_bytes = 0;
  std::string error;
};

// Validates an archive member path against traversal, absolute paths,
// backslashes, NTFS ADS (:), control chars, trailing spaces/dots, and DOS
// reserved device names. Exposed for unit tests.
bool ValidateArchiveMemberPath(const std::string& raw_name,
                               bool is_dir,
                               std::string& normalized_out,
                               std::string& error_out);

// Extracts a verified .tar.gz archive using a bounded streaming RFC-1952/1951
// + USTAR parser into `dest_dir` (which must not already exist or must be an
// empty non-reparse directory) and resolves `source_root`.
ArchiveExtractResult ExtractVerifiedSourceTarGz(const std::wstring& archive_path,
                                                const std::wstring& dest_dir);

}  // namespace kinaiya::setup

#endif  // KINAIYA_SETUP_ARCHIVE_H_

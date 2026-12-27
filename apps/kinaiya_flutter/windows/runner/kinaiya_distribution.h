#ifndef KINAIYA_DISTRIBUTION_H_
#define KINAIYA_DISTRIBUTION_H_

#include <string_view>

namespace kinaiya::win {

// Returns true iff `url` is an official immutable Kinaiya GitHub release tag
// page:
//   https://github.com/rgoza1996/Kinaiya/releases/tag/v<major>.<minor>.<patch>
// or
//   https://github.com/rgoza1996/Kinaiya/releases/tag/nightly-<build>-<12hex>
bool IsOfficialReleaseUrl(std::string_view url);

// Validates `IsOfficialReleaseUrl(url)` and opens the URL in the user's
// default browser via ShellExecuteW. Returns false for any rejected URL or
// shell launch failure.
bool OpenOfficialReleaseUrl(std::string_view url);

}  // namespace kinaiya::win

#endif  // KINAIYA_DISTRIBUTION_H_

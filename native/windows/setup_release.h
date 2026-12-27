#ifndef KINAIYA_SETUP_RELEASE_H_
#define KINAIYA_SETUP_RELEASE_H_

#include "setup_json.h"

#include <cstdint>
#include <functional>
#include <optional>
#include <string>

namespace kinaiya::setup {

inline constexpr uint64_t kMaxReleaseAssetBytes = 512ULL * 1024ULL * 1024ULL;

struct ReleaseArtifact {
  std::string name;
  std::string platform;
  std::string architecture;
  std::string role;
  std::string sha256;
  uint64_t size = 0;
  std::string url;
  std::wstring local_path;  // Populated for offline bundles or after download
};

struct ResolvedRelease {
  bool ok = false;
  bool offline_bundle = false;
  std::string channel;
  std::string tag;
  std::string version;
  int64_t build_number = 0;
  std::string source_sha;
  JsonValue manifest;
  ReleaseArtifact source_artifact;
  std::optional<ReleaseArtifact> desktop_artifact;
  std::optional<ReleaseArtifact> setup_artifact;
  std::string error;
};

// Validates release URLs and redirect targets matching packages/distribution/releases.py.
bool IsAllowedReleaseStartUrl(std::string_view url);
bool IsAllowedReleaseRedirect(std::string_view source_url,
                              std::string_view redirect_target);

// Validates release tag syntax (`vX.Y.Z` or `nightly-<build>-<12hex>`).
bool IsValidReleaseTag(std::string_view tag, std::string_view expected_channel = "");

// Validates a v1 release manifest JSON object matching packages/distribution/releases.py.
bool ValidateManifestV1(const JsonValue& manifest,
                        std::string_view expected_channel,
                        std::string& error_out);

// Computes lowercase hex SHA-256 of bytes or a non-reparse regular file using BCrypt.
bool ComputeBytesSha256(const uint8_t* data, size_t len, std::string& hex_out);
bool ComputeFileSha256(const std::wstring& path,
                       std::string& hex_out,
                       uint64_t& size_out,
                       std::string& error_out);

// Verifies an on-disk file against expected size and SHA-256.
bool VerifyArtifactFile(const std::wstring& path,
                        const ReleaseArtifact& artifact,
                        std::string& error_out);

// Resolves latest official GitHub release for `channel` ("stable" or "nightly").
ResolvedRelease ResolveOfficialRelease(std::string_view channel);

// Resolves and verifies a local offline release bundle directory containing
// `release-manifest.json` and the referenced artifacts.
ResolvedRelease ResolveOfflineBundle(const std::wstring& bundle_dir,
                                     std::string_view channel);

// Downloads `artifact` via WinHTTP (TLS 1.2+, max 3 CDN redirects) to `dest_path`
// while verifying byte size and BCrypt SHA-256.
bool DownloadAndVerifyArtifact(
    const ReleaseArtifact& artifact,
    const std::wstring& dest_path,
    const std::function<void(uint64_t downloaded, uint64_t total)>& progress_cb,
    std::string& error_out);

}  // namespace kinaiya::setup

#endif  // KINAIYA_SETUP_RELEASE_H_

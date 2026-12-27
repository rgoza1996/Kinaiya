#include "kinaiya_distribution.h"
#include "kinaiya_win_security.h"
#include "setup_archive.h"
#include "setup_install.h"
#include "setup_json.h"
#include "setup_preflight.h"
#include "setup_release.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <array>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <string>
#include <vector>

namespace fs = std::filesystem;
using namespace kinaiya::setup;
using namespace kinaiya::win;

namespace {

int g_failures = 0;

#define CHECK(cond)                                                          \
  do {                                                                       \
    if (!(cond)) {                                                           \
      std::cerr << "FAIL [" << __FILE__ << ":" << __LINE__ << "]: " << #cond \
                << "\n";                                                     \
      ++g_failures;                                                          \
    }                                                                        \
  } while (false)

struct TempDirGuard {
  std::wstring path;
  explicit TempDirGuard(const std::wstring& suffix) {
    wchar_t temp_root[MAX_PATH]{};
    DWORD n = ::GetTempPathW(MAX_PATH, temp_root);
    if (n == 0 || n >= MAX_PATH) std::abort();
    path = std::wstring(temp_root) + L"kinaiya_setup_test_" +
           std::to_wstring(::GetCurrentProcessId()) + L"_" + suffix;
    std::error_code ec;
    fs::remove_all(fs::path(path), ec);
    fs::create_directories(fs::path(path), ec);
  }
  ~TempDirGuard() {
    std::error_code ec;
    fs::remove_all(fs::path(path), ec);
  }
};

uint32_t CalcCrc32(const uint8_t* data, size_t len) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < len; ++i) {
    crc ^= data[i];
    for (int k = 0; k < 8; ++k) {
      crc = (crc & 1u) ? (0xEDB88320u ^ (crc >> 1)) : (crc >> 1);
    }
  }
  return ~crc;
}

void WriteOctal(uint8_t* dst, size_t width, uint64_t val) {
  std::memset(dst, '0', width - 1);
  dst[width - 1] = '\0';
  for (size_t i = width - 1; i > 0; --i) {
    dst[i - 1] = static_cast<uint8_t>('0' + (val & 7u));
    val >>= 3;
  }
}

struct TarEntrySpec {
  std::string name;
  char typeflag = '0';
  std::string data;
  std::string linkname;
  bool custom_magic_gnu = false;
};

std::vector<uint8_t> BuildRawTar(const std::vector<TarEntrySpec>& entries) {
  std::vector<uint8_t> tar;
  for (const auto& e : entries) {
    std::array<uint8_t, 512> hdr{};
    std::memcpy(hdr.data(), e.name.data(), std::min<size_t>(e.name.size(), 100));
    WriteOctal(hdr.data() + 100, 8, e.typeflag == '5' ? 0755 : 0644);
    WriteOctal(hdr.data() + 108, 8, 0);
    WriteOctal(hdr.data() + 116, 8, 0);
    WriteOctal(hdr.data() + 124, 12,
               e.typeflag == '5' ? 0 : static_cast<uint64_t>(e.data.size()));
    WriteOctal(hdr.data() + 136, 12, 1700000000ULL);
    std::memset(hdr.data() + 148, ' ', 8);
    hdr[156] = static_cast<uint8_t>(e.typeflag);
    if (!e.linkname.empty()) {
      std::memcpy(hdr.data() + 157, e.linkname.data(),
                  std::min<size_t>(e.linkname.size(), 100));
    }
    if (!e.custom_magic_gnu) {
      std::memcpy(hdr.data() + 257, "ustar\0", 6);
      hdr[263] = '0';
      hdr[264] = '0';
    }
    uint32_t sum = 0;
    for (uint8_t b : hdr) sum += b;
    WriteOctal(hdr.data() + 148, 7, sum);
    hdr[155] = ' ';
    tar.insert(tar.end(), hdr.begin(), hdr.end());

    if (e.typeflag != '5' && !e.data.empty()) {
      tar.insert(tar.end(), e.data.begin(), e.data.end());
      size_t rem = e.data.size() % 512;
      if (rem != 0) {
        tar.insert(tar.end(), 512 - rem, 0);
      }
    }
  }
  tar.insert(tar.end(), 1024, 0);
  return tar;
}

std::vector<uint8_t> WrapGzipStored(const std::vector<uint8_t>& raw,
                                    bool corrupt_crc = false,
                                    bool corrupt_isize = false) {
  std::vector<uint8_t> gz = {0x1F, 0x8B, 0x08, 0x00, 0, 0, 0, 0, 0x00, 0x03};
  size_t off = 0;
  while (off < raw.size() || (raw.empty() && off == 0)) {
    size_t chunk = std::min<size_t>(65535u, raw.size() - off);
    bool last = (off + chunk == raw.size());
    gz.push_back(last ? 0x01 : 0x00);  // BFINAL | BTYPE=00 (stored)
    uint16_t len = static_cast<uint16_t>(chunk);
    uint16_t nlen = static_cast<uint16_t>(~len);
    gz.push_back(static_cast<uint8_t>(len & 0xFF));
    gz.push_back(static_cast<uint8_t>((len >> 8) & 0xFF));
    gz.push_back(static_cast<uint8_t>(nlen & 0xFF));
    gz.push_back(static_cast<uint8_t>((nlen >> 8) & 0xFF));
    gz.insert(gz.end(), raw.begin() + static_cast<ptrdiff_t>(off),
              raw.begin() + static_cast<ptrdiff_t>(off + chunk));
    off += chunk;
    if (raw.empty()) break;
  }
  uint32_t crc = CalcCrc32(raw.data(), raw.size());
  if (corrupt_crc) crc ^= 0xDEADBEEFu;
  uint32_t isize = static_cast<uint32_t>(raw.size() & 0xFFFFFFFFu);
  if (corrupt_isize) isize ^= 1u;
  for (int i = 0; i < 4; ++i) gz.push_back(static_cast<uint8_t>((crc >> (8 * i)) & 0xFF));
  for (int i = 0; i < 4; ++i) gz.push_back(static_cast<uint8_t>((isize >> (8 * i)) & 0xFF));
  return gz;
}

bool WriteBinary(const std::wstring& path, const std::vector<uint8_t>& bytes) {
  HANDLE h = ::CreateFileW(path.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS,
                           FILE_ATTRIBUTE_NORMAL, nullptr);
  if (h == INVALID_HANDLE_VALUE) return false;
  DWORD written = 0;
  BOOL ok = bytes.empty() ? TRUE
                          : ::WriteFile(h, bytes.data(),
                                        static_cast<DWORD>(bytes.size()),
                                        &written, nullptr);
  ::CloseHandle(h);
  return ok && (bytes.empty() || written == bytes.size());
}

void TestStrictJsonParser() {
  auto ok_res = ParseStrictJson(
      R"({"a":1,"b":true,"c":"hi\u2603\ud83d\ude00","d":[null,-2.5]})");
  CHECK(ok_res.ok);
  CHECK(ok_res.value.GetInt("a") == 1);
  CHECK(ok_res.value.GetBool("b") == true);
  CHECK(ok_res.value.Find("d")->as_array().size() == 2);

  // Duplicate keys rejected (top-level and nested)
  CHECK(!ParseStrictJson(R"({"a":1,"a":2})").ok);
  CHECK(!ParseStrictJson(R"({"outer":{"x":1,"x":2}})").ok);

  // Depth limit (32 allowed, 33 rejected)
  std::string d32(32, '[');
  d32 += std::string(32, ']');
  CHECK(ParseStrictJson(d32).ok);
  std::string d33(33, '[');
  d33 += std::string(33, ']');
  CHECK(!ParseStrictJson(d33).ok);

  // Size limit (> 1 MiB rejected)
  std::string big(1024u * 1024u + 10u, ' ');
  CHECK(!ParseStrictJson(big).ok);

  // Strict UTF-8, lone surrogate, leading zero, control char, trailing garbage
  CHECK(!ParseStrictJson("{\"k\":\"\xFF\"}").ok);
  CHECK(!ParseStrictJson(R"({"k":"\ud800"})").ok);
  CHECK(!ParseStrictJson(R"({"k":01})").ok);
  CHECK(!ParseStrictJson("{\"k\":\"\x01\"}").ok);
  CHECK(!ParseStrictJson(R"({"k":1} extra)").ok);
}

void TestBCryptSha256() {
  std::string h1;
  CHECK(ComputeBytesSha256(nullptr, 0, h1));
  CHECK(h1 == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");

  const uint8_t abc[] = {'a', 'b', 'c'};
  std::string h2;
  CHECK(ComputeBytesSha256(abc, 3, h2));
  CHECK(h2 == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");

  TempDirGuard dir(L"sha");
  std::wstring f = dir.path + L"\\abc.bin";
  CHECK(WriteBinary(f, {'a', 'b', 'c'}));

  ReleaseArtifact art;
  art.name = "abc.bin";
  art.size = 3;
  art.sha256 = h2;
  std::string err;
  CHECK(VerifyArtifactFile(f, art, err));

  art.size = 4;
  CHECK(!VerifyArtifactFile(f, art, err));
  art.size = 3;
  art.sha256 = h1;
  CHECK(!VerifyArtifactFile(f, art, err));
}

void TestReleaseAllowlistAndManifestV1() {
  // URL allowlist
  CHECK(IsAllowedReleaseStartUrl("https://api.github.com/repos/rgoza1996/Kinaiya/releases/latest"));
  CHECK(IsAllowedReleaseStartUrl("https://api.github.com/repos/rgoza1996/Kinaiya/releases?per_page=100&page=1"));
  CHECK(!IsAllowedReleaseStartUrl("https://api.github.com/repos/rgoza1996/Kinaiya/releases?per_page=100&page=6"));
  CHECK(IsAllowedReleaseStartUrl("https://github.com/rgoza1996/Kinaiya/releases/download/v1.2.3/kinaiya-v1.2.3-source.tar.gz"));
  CHECK(!IsAllowedReleaseStartUrl("https://github.com/rgoza1996/Kinaiya/releases/download/main/kinaiya.tar.gz"));
  CHECK(!IsAllowedReleaseStartUrl("https://evil.example.com/releases/latest"));

  // Redirect allowlist
  std::string dl = "https://github.com/rgoza1996/Kinaiya/releases/download/v1.2.3/kinaiya-v1.2.3-source.tar.gz";
  CHECK(IsAllowedReleaseRedirect(dl, "https://release-assets.githubusercontent.com/abc/123"));
  CHECK(IsAllowedReleaseRedirect(dl, "https://objects.githubusercontent.com/github-production-release-asset/1"));
  CHECK(!IsAllowedReleaseRedirect(dl, "http://objects.githubusercontent.com/downgrade"));
  CHECK(!IsAllowedReleaseRedirect(dl, "https://objects.githubusercontent.com/a#frag"));
  CHECK(!IsAllowedReleaseRedirect(dl, "https://evil.example.com/payload"));
  CHECK(!IsAllowedReleaseRedirect("https://api.github.com/repos/rgoza1996/Kinaiya/releases/latest",
                                  "https://objects.githubusercontent.com/x"));

  // Manifest v1 validation (with multi-role Windows setup + desktop + Linux source)
  const std::string sha40(40, 'a');
  const std::string sha64(64, 'b');
  std::string valid_manifest_str =
      std::string(R"({
        "schema_version": 1,
        "channel": "stable",
        "version": "1.2.3",
        "build_number": 42,
        "source_sha": ")") + sha40 + R"(",
        "protocol_min": 1,
        "protocol_max": 1,
        "state_schema": 1,
        "min_updater": 1,
        "artifacts": [
          {
            "name": "kinaiya-v1.2.3-source.tar.gz",
            "platform": "linux",
            "architecture": "any",
            "role": "source",
            "sha256": ")" + sha64 + R"(",
            "size": 1024,
            "url": "https://github.com/rgoza1996/Kinaiya/releases/download/v1.2.3/kinaiya-v1.2.3-source.tar.gz"
          },
          {
            "name": "kinaiya-v1.2.3-windows-x86_64-setup.exe",
            "platform": "windows",
            "architecture": "x86_64",
            "role": "setup",
            "sha256": ")" + sha64 + R"(",
            "size": 2048,
            "url": "https://github.com/rgoza1996/Kinaiya/releases/download/v1.2.3/kinaiya-v1.2.3-windows-x86_64-setup.exe"
          },
          {
            "name": "kinaiya-v1.2.3-windows-x86_64-desktop.zip",
            "platform": "windows",
            "architecture": "x86_64",
            "role": "desktop",
            "sha256": ")" + sha64 + R"(",
            "size": 4096,
            "url": "https://github.com/rgoza1996/Kinaiya/releases/download/v1.2.3/kinaiya-v1.2.3-windows-x86_64-desktop.zip"
          }
        ]
      })";
  auto mp = ParseStrictJson(valid_manifest_str);
  CHECK(mp.ok);
  std::string err;
  CHECK(ValidateManifestV1(mp.value, "stable", err));
  CHECK(!ValidateManifestV1(mp.value, "nightly", err));

  // Mutate to bad schema_version, bad url, duplicate role tuple -> all rejected
  JsonValue bad = mp.value;
  bad.Set("schema_version", JsonValue::Int(2));
  CHECK(!ValidateManifestV1(bad, "stable", err));

  JsonValue bad_url = mp.value;
  bad_url.FindMut("artifacts")->as_array_mut()[0].Set(
      "url", JsonValue::String("https://evil.example.com/x.tar.gz"));
  CHECK(!ValidateManifestV1(bad_url, "stable", err));

  JsonValue dup_role = mp.value;
  dup_role.FindMut("artifacts")->as_array_mut()[2].Set("role", JsonValue::String("setup"));
  CHECK(!ValidateManifestV1(dup_role, "stable", err));

  // Official release URL helper from shared kinaiya_distribution.cpp
  CHECK(IsOfficialReleaseUrl("https://github.com/rgoza1996/Kinaiya/releases/tag/v1.2.3"));
  CHECK(!IsOfficialReleaseUrl("https://github.com/rgoza1996/Kinaiya/releases/tag/main"));
}

void TestArchiveValidationAndExtraction() {
  std::string norm, err;
  CHECK(ValidateArchiveMemberPath("pkg/core/app.py", false, norm, err));
  CHECK(norm == "pkg/core/app.py");
  CHECK(ValidateArchiveMemberPath("pkg/core/", true, norm, err));
  CHECK(norm == "pkg/core");

  // Adversarial member paths rejected
  CHECK(!ValidateArchiveMemberPath("../evil.txt", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/../../evil.txt", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("/abs/path.txt", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg\\win.txt", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/file.txt:ads", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/CON", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/nul.txt", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/COM1", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/LPT9.log", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/trail ", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/trail.", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/./x.txt", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg//x.txt", false, norm, err));
  CHECK(!ValidateArchiveMemberPath("pkg/\x07.txt", false, norm, err));

  TempDirGuard dir(L"archive");
  // Valid .tar.gz extraction
  auto valid_tar = BuildRawTar({
      {"kinaiya-src/", '5', "", ""},
      {"kinaiya-src/pyproject.toml", '0', "[project]\nname='kinaiya'\n", ""},
      {"kinaiya-src/requirements-runtime.lock", '0', "fastapi==0.1\n", ""},
      {"kinaiya-src/release-identity.json", '0', "{\"channel\":\"stable\"}\n", ""},
  });
  std::wstring valid_tgz = dir.path + L"\\valid.tar.gz";
  CHECK(WriteBinary(valid_tgz, WrapGzipStored(valid_tar)));
  auto ext = ExtractVerifiedSourceTarGz(valid_tgz, dir.path + L"\\out_ok");
  CHECK(ext.ok);
  CHECK(ext.entry_count == 4);
  CHECK(fs::exists(fs::path(ext.source_root) / "pyproject.toml"));

  // Corrupted gzip CRC-32 rejected
  std::wstring bad_crc = dir.path + L"\\bad_crc.tar.gz";
  CHECK(WriteBinary(bad_crc, WrapGzipStored(valid_tar, true, false)));
  CHECK(!ExtractVerifiedSourceTarGz(bad_crc, dir.path + L"\\out_bad_crc").ok);

  // Corrupted gzip ISIZE rejected
  std::wstring bad_isize = dir.path + L"\\bad_isize.tar.gz";
  CHECK(WriteBinary(bad_isize, WrapGzipStored(valid_tar, false, true)));
  CHECK(!ExtractVerifiedSourceTarGz(bad_isize, dir.path + L"\\out_bad_isize").ok);

  // Symlink entry rejected
  auto sym_tar = BuildRawTar({
      {"kinaiya-src/link", '2', "", "../target"},
  });
  std::wstring sym_tgz = dir.path + L"\\sym.tar.gz";
  CHECK(WriteBinary(sym_tgz, WrapGzipStored(sym_tar)));
  CHECK(!ExtractVerifiedSourceTarGz(sym_tgz, dir.path + L"\\out_sym").ok);

  // PAX extension entry rejected
  auto pax_tar = BuildRawTar({
      {"PaxHeaders.0/file", 'x', "12 path=a\n", ""},
  });
  std::wstring pax_tgz = dir.path + L"\\pax.tar.gz";
  CHECK(WriteBinary(pax_tgz, WrapGzipStored(pax_tar)));
  CHECK(!ExtractVerifiedSourceTarGz(pax_tgz, dir.path + L"\\out_pax").ok);

  // Case-colliding entry rejected
  auto case_tar = BuildRawTar({
      {"kinaiya-src/pyproject.toml", '0', "a", ""},
      {"kinaiya-src/PyProject.toml", '0', "b", ""},
  });
  std::wstring case_tgz = dir.path + L"\\case.tar.gz";
  CHECK(WriteBinary(case_tgz, WrapGzipStored(case_tar)));
  CHECK(!ExtractVerifiedSourceTarGz(case_tgz, dir.path + L"\\out_case").ok);

  // Non-USTAR / GNU oldgnu header rejected
  auto gnu_tar = BuildRawTar({
      {"kinaiya-src/pyproject.toml", '0', "a", "", true},
  });
  std::wstring gnu_tgz = dir.path + L"\\gnu.tar.gz";
  CHECK(WriteBinary(gnu_tgz, WrapGzipStored(gnu_tar)));
  CHECK(!ExtractVerifiedSourceTarGz(gnu_tgz, dir.path + L"\\out_gnu").ok);

  // Real dynamic Huffman (BTYPE=2) gzipped USTAR archive generated by Python tarfile+gzip
  const std::vector<uint8_t> dyn_tgz_bytes = {
      0x1f, 0x8b, 0x08, 0x00, 0x42, 0x45, 0x30, 0x6b, 0x02, 0xff, 0xed, 0xd5,
      0xbd, 0x6e, 0xc3, 0x20, 0x14, 0x86, 0x61, 0x66, 0x5f, 0x45, 0x36, 0x4f,
      0x25, 0x90, 0x38, 0xde, 0x7c, 0x25, 0x51, 0x07, 0x64, 0x51, 0x89, 0x26,
      0x06, 0x07, 0x70, 0xa4, 0xdc, 0x7d, 0xc9, 0x4f, 0x97, 0x4c, 0x19, 0x2a,
      0x3a, 0xe4, 0x7d, 0x96, 0x03, 0x47, 0x9f, 0x84, 0x10, 0x12, 0x27, 0xc5,
      0x71, 0x3d, 0x5f, 0xe6, 0x18, 0xbe, 0xed, 0x98, 0x65, 0x0e, 0xd3, 0x51,
      0xfc, 0x39, 0x55, 0xf4, 0x5d, 0x77, 0xab, 0xc5, 0x73, 0xdd, 0x14, 0xbf,
      0xeb, 0x7b, 0x5f, 0xeb, 0xae, 0xeb, 0xc5, 0x4a, 0x89, 0x0a, 0x96, 0x94,
      0x4d, 0x2c, 0xc7, 0x8b, 0xf7, 0xb4, 0x7f, 0x3c, 0xfd, 0x67, 0xe3, 0xcd,
      0x64, 0x87, 0xf6, 0xe0, 0xbc, 0x71, 0x17, 0xd3, 0x36, 0x67, 0x1b, 0x93,
      0x0b, 0x7e, 0x68, 0xb5, 0x54, 0x6d, 0x43, 0x8c, 0x18, 0x31, 0x62, 0x15,
      0x62, 0x02, 0x15, 0xa5, 0x32, 0xff, 0xa3, 0x3d, 0x2d, 0x2e, 0xda, 0xc9,
      0xfa, 0x9c, 0x3e, 0xe2, 0xe2, 0xb3, 0x9b, 0xac, 0x3c, 0x86, 0xf1, 0x50,
      0x67, 0xfe, 0xab, 0x9d, 0x7e, 0x9e, 0xff, 0xdb, 0x5e, 0x2b, 0xe6, 0x7f,
      0x0d, 0x5f, 0xa6, 0xdc, 0x7f, 0x76, 0xc3, 0xa0, 0xa4, 0xd6, 0x3b, 0xa9,
      0x9a, 0xe5, 0xec, 0xc6, 0x10, 0xfd, 0xb5, 0xb1, 0x55, 0x65, 0x4f, 0xe0,
      0xc5, 0x00, 0x7f, 0x09, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
      0x00, 0x80, 0xff, 0xf5, 0x03, 0x62, 0xb3, 0x5a, 0x65, 0x00, 0x28, 0x00,
      0x00
  };
  std::wstring dyn_tgz = dir.path + L"\\dyn.tar.gz";
  CHECK(WriteBinary(dyn_tgz, dyn_tgz_bytes));
  auto dyn_ext = ExtractVerifiedSourceTarGz(dyn_tgz, dir.path + L"\\out_dyn");
  CHECK(dyn_ext.ok);
  CHECK(dyn_ext.entry_count == 2);
  CHECK(fs::exists(fs::path(dyn_ext.source_root) / "pyproject.toml"));
  CHECK(fs::exists(fs::path(dyn_ext.source_root) / "requirements-runtime.lock"));
}

void TestPreflightAndLayoutSecurity() {
  std::string err;
  bool elevated = IsProcessElevatedOrAdmin(err);

  uint32_t build = 0;
  std::string arch;
  CHECK(CheckWindows11X64(build, arch, err));
  CHECK(build >= 22000);
  CHECK(arch == "AMD64");

  TempDirGuard dir(L"layout");
  InstallLayout lay;
  lay.install = dir.path + L"\\install";
  lay.data = dir.path + L"\\data";
  lay.config = dir.path + L"\\config\\config.json";
  lay.workspace = dir.path + L"\\workspace";
  lay.cache = dir.path + L"\\cache";
  lay.bin = dir.path + L"\\bin";
  uint64_t free_b = 0;
  CHECK(ValidateDisjointLayout(lay, free_b, err));
  CHECK(free_b >= kMinFreeDiskBytes);

  // Overlapping / nested layout rejected
  InstallLayout overlap = lay;
  overlap.data = lay.install + L"\\sub";
  CHECK(!ValidateDisjointLayout(overlap, free_b, err));

  // Protected OS root & UNC rejected
  InstallLayout bad_root = lay;
  bad_root.install = L"C:\\";
  CHECK(!ValidateDisjointLayout(bad_root, free_b, err));

  InstallLayout bad_win = lay;
  bad_win.install = L"C:\\Windows\\Kinaiya";
  CHECK(!ValidateDisjointLayout(bad_win, free_b, err));

  InstallLayout bad_unc = lay;
  bad_unc.install = L"\\\\server\\share\\kinaiya";
  CHECK(!ValidateDisjointLayout(bad_unc, free_b, err));

  // Reparse-point junction ancestor rejected
  std::wstring real_target = dir.path + L"\\real_target";
  std::wstring junc = dir.path + L"\\junc";
  fs::create_directories(real_target);
  std::wstring cmd = L"cmd.exe /d /c mklink /J \"" + junc + L"\" \"" + real_target + L"\" >nul 2>&1";
  STARTUPINFOW si{};
  si.cb = sizeof(si);
  PROCESS_INFORMATION pi{};
  if (::CreateProcessW(nullptr, cmd.data(), nullptr, nullptr, FALSE,
                       CREATE_NO_WINDOW, nullptr, nullptr, &si, &pi)) {
    ::WaitForSingleObject(pi.hProcess, 5000);
    ::CloseHandle(pi.hThread);
    ::CloseHandle(pi.hProcess);
  }
  if (fs::exists(junc)) {
    InstallLayout jlay = lay;
    jlay.install = junc + L"\\install";
    CHECK(!ValidateDisjointLayout(jlay, free_b, err));
    ::RemoveDirectoryW(junc.c_str());
  }

  // Step A AppContainer probe via RunHostPreflight
  PreflightReport rep = RunHostPreflight(lay, L"", true);
  if (!elevated) {
    if (!rep.ok || rep.sandbox_probe != "step_a_passed") {
      std::string py_u8;
      kinaiya::win::WideToUtf8(rep.python.executable, py_u8);
      std::cerr << "RunHostPreflight diagnostic: ok=" << (rep.ok ? "true" : "false")
                << " sandbox_probe=" << rep.sandbox_probe
                << " python=" << py_u8
                << " error=" << rep.error << "\n";
    }
    CHECK(rep.ok);
    CHECK(rep.sandbox_probe == "step_a_passed");
  } else {
    // GitHub-hosted windows-latest runs as runneradmin: verify fail-closed
    // elevation refusal AND still exercise the real Step A AppContainer probe.
    CHECK(!rep.ok);
    CHECK(rep.elevated_or_admin);
    PythonCandidate py;
    std::string py_err;
    CHECK(DiscoverQualifiedPython(L"", py, py_err));
    std::string probe_err;
    const bool probe_ok = RunStepAAppContainerProbe(py, probe_err);
    if (!probe_ok) {
      std::string py_u8;
      kinaiya::win::WideToUtf8(py.executable, py_u8);
      std::cerr << "Step A AppContainer probe diagnostic: python=" << py_u8
                << " error=" << probe_err << "\n";
    }
    CHECK(probe_ok);
  }
}

}  // namespace

int main() {
  TestStrictJsonParser();
  TestBCryptSha256();
  TestReleaseAllowlistAndManifestV1();
  TestArchiveValidationAndExtraction();
  TestPreflightAndLayoutSecurity();

  if (g_failures > 0) {
    std::cerr << g_failures << " test check(s) FAILED.\n";
    return 1;
  }
  std::cout << "All kinaiya_setup_tests checks PASSED.\n";
  return 0;
}

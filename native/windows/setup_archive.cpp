#include "setup_archive.h"

#include "kinaiya_win_security.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cstring>
#include <unordered_set>
#include <vector>

namespace kinaiya::setup {

namespace {

uint32_t UpdateCrc32(uint32_t crc, const uint8_t* data, size_t len) {
  static const std::array<uint32_t, 256> kTable = []() {
    std::array<uint32_t, 256> t{};
    for (uint32_t i = 0; i < 256; ++i) {
      uint32_t c = i;
      for (int k = 0; k < 8; ++k) {
        c = (c & 1u) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
      }
      t[i] = c;
    }
    return t;
  }();
  crc = ~crc;
  for (size_t i = 0; i < len; ++i) {
    crc = kTable[(crc ^ data[i]) & 0xFFu] ^ (crc >> 8);
  }
  return ~crc;
}

std::string ToAsciiLower(std::string_view s) {
  std::string out;
  out.reserve(s.size());
  for (unsigned char c : s) {
    if (c >= 'A' && c <= 'Z') {
      out.push_back(static_cast<char>(c - 'A' + 'a'));
    } else {
      out.push_back(static_cast<char>(c));
    }
  }
  return out;
}

bool IsDosReservedName(std::string_view segment) {
  // Check stem before first '.'
  size_t dot = segment.find('.');
  std::string stem = ToAsciiLower(dot == std::string_view::npos ? segment : segment.substr(0, dot));
  if (stem == "con" || stem == "prn" || stem == "aux" || stem == "nul") {
    return true;
  }
  if (stem.size() == 4 &&
      (stem.substr(0, 3) == "com" || stem.substr(0, 3) == "lpt") &&
      stem[3] >= '1' && stem[3] <= '9') {
    return true;
  }
  return false;
}

bool CreateDirChainNoReparse(const std::wstring& dir_path) {
  if (dir_path.empty()) return false;
  std::wstring cur;
  size_t i = 0;
  if (dir_path.size() >= 3 && dir_path[1] == L':' &&
      (dir_path[2] == L'\\' || dir_path[2] == L'/')) {
    cur.assign(dir_path, 0, 3);
    i = 3;
  }
  while (i <= dir_path.size()) {
    size_t next = dir_path.find_first_of(L"\\/", i);
    std::wstring seg = (next == std::wstring_view::npos)
                           ? dir_path.substr(i)
                           : dir_path.substr(i, next - i);
    if (!seg.empty()) {
      if (!cur.empty() && cur.back() != L'\\' && cur.back() != L'/') {
        cur.push_back(L'\\');
      }
      cur += seg;
      DWORD attrs = ::GetFileAttributesW(cur.c_str());
      if (attrs == INVALID_FILE_ATTRIBUTES) {
        if (!::CreateDirectoryW(cur.c_str(), nullptr)) {
          if (::GetLastError() != ERROR_ALREADY_EXISTS) return false;
          attrs = ::GetFileAttributesW(cur.c_str());
          if (attrs == INVALID_FILE_ATTRIBUTES ||
              (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 ||
              (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
            return false;
          }
        }
      } else {
        if ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 ||
            (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0) {
          return false;
        }
      }
    }
    if (next == std::wstring::npos) break;
    i = next + 1;
  }
  return true;
}

class FileByteReader {
 public:
  explicit FileByteReader(HANDLE h) : handle_(h), buf_(65536) {}

  bool ReadByte(uint8_t& out) {
    if (pos_ >= len_) {
      if (!Refill()) return false;
    }
    out = buf_[pos_++];
    return true;
  }

  bool PeekByte(uint8_t& out) {
    if (pos_ >= len_) {
      if (!Refill()) return false;
    }
    out = buf_[pos_];
    return true;
  }

  bool ReadBytes(uint8_t* dst, size_t n) {
    size_t off = 0;
    while (off < n) {
      if (pos_ >= len_) {
        if (!Refill()) return false;
      }
      size_t avail = len_ - pos_;
      size_t take = std::min(avail, n - off);
      std::memcpy(dst + off, buf_.data() + pos_, take);
      pos_ += take;
      off += take;
    }
    return true;
  }

  bool IsEof() {
    if (pos_ < len_) return false;
    return !Refill();
  }

 private:
  bool Refill() {
    if (eof_) return false;
    DWORD got = 0;
    if (!::ReadFile(handle_, buf_.data(), static_cast<DWORD>(buf_.size()), &got, nullptr)) {
      io_error_ = true;
      eof_ = true;
      return false;
    }
    if (got == 0) {
      eof_ = true;
      return false;
    }
    pos_ = 0;
    len_ = static_cast<size_t>(got);
    return true;
  }

 public:
  bool io_error() const { return io_error_; }

 private:
  HANDLE handle_;
  std::vector<uint8_t> buf_;
  size_t pos_ = 0;
  size_t len_ = 0;
  bool eof_ = false;
  bool io_error_ = false;
};

class BitReader {
 public:
  explicit BitReader(FileByteReader& reader) : reader_(reader) {}

  bool EnsureBits(int n) {
    while (bit_count_ < n) {
      uint8_t b = 0;
      if (!reader_.ReadByte(b)) return false;
      bit_buf_ |= static_cast<uint32_t>(b) << bit_count_;
      bit_count_ += 8;
    }
    return true;
  }

  bool ReadBits(int n, uint32_t& out) {
    if (n == 0) {
      out = 0;
      return true;
    }
    if (!EnsureBits(n)) return false;
    out = bit_buf_ & ((1u << n) - 1u);
    bit_buf_ >>= n;
    bit_count_ -= n;
    return true;
  }

  void AlignToByte() {
    int discard = bit_count_ & 7;
    bit_buf_ >>= discard;
    bit_count_ -= discard;
  }

  bool ReadAlignedBytes(uint8_t* dst, size_t n) {
    AlignToByte();
    size_t i = 0;
    while (i < n && bit_count_ >= 8) {
      dst[i++] = static_cast<uint8_t>(bit_buf_ & 0xFFu);
      bit_buf_ >>= 8;
      bit_count_ -= 8;
    }
    if (i < n) {
      return reader_.ReadBytes(dst + i, n - i);
    }
    return true;
  }

 private:
  FileByteReader& reader_;
  uint32_t bit_buf_ = 0;
  int bit_count_ = 0;
};

struct HuffmanTree {
  static constexpr int kMaxBits = 15;
  static constexpr int kMaxSyms = 320;
  std::array<uint16_t, kMaxBits + 1> count{};
  std::array<uint16_t, kMaxSyms> symbol{};
  int num_syms = 0;

  bool Build(const uint8_t* lengths, int n) {
    if (n <= 0 || n > kMaxSyms) return false;
    num_syms = n;
    count.fill(0);
    for (int i = 0; i < n; ++i) {
      if (lengths[i] > kMaxBits) return false;
      count[lengths[i]]++;
    }
    if (count[0] == n) {
      // Allow empty distance tree only if unused; caller handles if needed.
      return true;
    }
    int left = 1;
    for (int len = 1; len <= kMaxBits; ++len) {
      left <<= 1;
      left -= count[len];
      if (left < 0) return false;  // Over-subscribed
    }
    std::array<uint16_t, kMaxBits + 1> offs{};
    for (int len = 1; len < kMaxBits; ++len) {
      offs[len + 1] = static_cast<uint16_t>(offs[len] + count[len]);
    }
    for (int sym = 0; sym < n; ++sym) {
      if (lengths[sym] != 0) {
        symbol[offs[lengths[sym]]++] = static_cast<uint16_t>(sym);
      }
    }
    return true;
  }

  bool Decode(BitReader& br, uint16_t& sym_out) const {
    int code = 0;
    int first = 0;
    int index = 0;
    for (int len = 1; len <= kMaxBits; ++len) {
      uint32_t bit = 0;
      if (!br.ReadBits(1, bit)) return false;
      code |= static_cast<int>(bit);
      int cnt = count[len];
      if (code - cnt < first) {
        sym_out = symbol[index + (code - first)];
        return true;
      }
      index += cnt;
      first += cnt;
      first <<= 1;
      code <<= 1;
    }
    return false;
  }
};

const HuffmanTree& FixedLitLenTree() {
  static const HuffmanTree tree = []() {
    HuffmanTree t;
    std::array<uint8_t, 288> lengths{};
    for (int i = 0; i <= 143; ++i) lengths[i] = 8;
    for (int i = 144; i <= 255; ++i) lengths[i] = 9;
    for (int i = 256; i <= 279; ++i) lengths[i] = 7;
    for (int i = 280; i <= 287; ++i) lengths[i] = 8;
    t.Build(lengths.data(), 288);
    return t;
  }();
  return tree;
}

const HuffmanTree& FixedDistTree() {
  static const HuffmanTree tree = []() {
    HuffmanTree t;
    std::array<uint8_t, 32> lengths{};
    lengths.fill(5);
    t.Build(lengths.data(), 32);
    return t;
  }();
  return tree;
}

bool ParseOctalField(const uint8_t* p, size_t len, uint64_t& val_out) {
  size_t i = 0;
  while (i < len && (p[i] == ' ' || p[i] == '\0')) ++i;
  if (i == len) {
    val_out = 0;
    return true;
  }
  uint64_t v = 0;
  bool any = false;
  for (; i < len; ++i) {
    if (p[i] == '\0' || p[i] == ' ') break;
    if (p[i] < '0' || p[i] > '7') return false;
    any = true;
    uint64_t digit = static_cast<uint64_t>(p[i] - '0');
    if (v > (UINT64_MAX - digit) / 8ULL) return false;
    v = (v << 3) | digit;
  }
  for (; i < len; ++i) {
    if (p[i] != '\0' && p[i] != ' ') return false;
  }
  val_out = v;
  return any;
}

class UstarExtractorSink {
 public:
  explicit UstarExtractorSink(std::wstring dest_dir)
      : dest_dir_(std::move(dest_dir)) {}

  ~UstarExtractorSink() { CloseCurrentFile(); }

  bool Feed(const uint8_t* data, size_t len, std::string& err) {
    size_t off = 0;
    while (off < len) {
      if (done_end_of_archive_) {
        // Consume any trailing zero padding blocks inside the tar stream,
        // rejecting non-zero garbage after the double-zero end marker.
        size_t take = std::min<size_t>(len - off, 512 - block_pos_);
        for (size_t k = 0; k < take; ++k) {
          if (data[off + k] != 0) {
            err = "Unexpected non-zero tar data after end-of-archive";
            return false;
          }
        }
        block_pos_ = (block_pos_ + take) % 512;
        off += take;
        continue;
      }

      if (state_ == State::kHeader) {
        size_t need = 512 - block_pos_;
        size_t take = std::min(need, len - off);
        std::memcpy(block_.data() + block_pos_, data + off, take);
        block_pos_ += take;
        off += take;
        if (block_pos_ == 512) {
          block_pos_ = 0;
          if (!ProcessHeader(err)) return false;
        }
      } else if (state_ == State::kFileData) {
        uint64_t remain = current_file_size_ - current_file_written_;
        size_t take = static_cast<size_t>(
            std::min<uint64_t>(remain, static_cast<uint64_t>(len - off)));
        if (take > 0) {
          DWORD written = 0;
          if (!::WriteFile(current_file_, data + off, static_cast<DWORD>(take),
                           &written, nullptr) ||
              written != take) {
            err = "Failed writing extracted file bytes";
            CloseCurrentFile();
            return false;
          }
          current_file_written_ += take;
          off += take;
        }
        if (current_file_written_ == current_file_size_) {
          CloseCurrentFile();
          size_t rem_block = static_cast<size_t>(current_file_size_ % 512ULL);
          if (rem_block == 0) {
            state_ = State::kHeader;
          } else {
            padding_remaining_ = 512 - rem_block;
            state_ = State::kFilePadding;
          }
        }
      } else if (state_ == State::kFilePadding) {
        size_t take = std::min(padding_remaining_, len - off);
        padding_remaining_ -= take;
        off += take;
        if (padding_remaining_ == 0) {
          state_ = State::kHeader;
        }
      }
    }
    return true;
  }

  bool Finish(std::string& err) const {
    if (state_ != State::kHeader || block_pos_ != 0) {
      err = "Truncated tar archive";
      return false;
    }
    return true;
  }

  size_t entry_count() const { return seen_lower_.size(); }
  uint64_t total_file_bytes() const { return total_file_bytes_; }

 private:
  enum class State {
    kHeader,
    kFileData,
    kFilePadding,
  };

  void CloseCurrentFile() {
    if (current_file_ != INVALID_HANDLE_VALUE) {
      ::CloseHandle(current_file_);
      current_file_ = INVALID_HANDLE_VALUE;
    }
  }

  bool ProcessHeader(std::string& err) {
    bool all_zero = true;
    for (uint8_t b : block_) {
      if (b != 0) {
        all_zero = false;
        break;
      }
    }
    if (all_zero) {
      ++zero_blocks_;
      if (zero_blocks_ >= 2) {
        done_end_of_archive_ = true;
      }
      return true;
    }
    zero_blocks_ = 0;

    // Verify tar header checksum (unsigned byte sum with chksum[148..156) as spaces)
    uint64_t expected_sum = 0;
    if (!ParseOctalField(block_.data() + 148, 8, expected_sum)) {
      err = "Invalid tar header checksum field";
      return false;
    }
    uint32_t actual_sum = 0;
    for (size_t i = 0; i < 512; ++i) {
      actual_sum += (i >= 148 && i < 156) ? static_cast<uint32_t>(' ')
                                          : static_cast<uint32_t>(block_[i]);
    }
    if (actual_sum != expected_sum) {
      err = "Tar header checksum mismatch";
      return false;
    }

    char typeflag = static_cast<char>(block_[156]);
    if (typeflag != '0' && typeflag != '\0' && typeflag != '5') {
      err = "Unsafe tar member type (only regular files and directories allowed)";
      return false;
    }
    const bool is_dir = (typeflag == '5');

    // Linkname must be empty
    if (block_[157] != 0) {
      err = "Unsafe tar member: non-empty linkname";
      return false;
    }

    // Enforce strict POSIX USTAR ("ustar\0" + version "00"); reject GNU oldgnu / PAX / non-USTAR
    if (std::memcmp(block_.data() + 257, "ustar\0", 6) != 0 ||
        block_[263] != '0' || block_[264] != '0') {
      err = "Non-USTAR archive header refused (exact ustar\\0 + 00 required)";
      return false;
    }
    std::string name_part(reinterpret_cast<const char*>(block_.data()),
                          strnlen(reinterpret_cast<const char*>(block_.data()), 100));
    std::string prefix(reinterpret_cast<const char*>(block_.data() + 345),
                       strnlen(reinterpret_cast<const char*>(block_.data() + 345), 155));
    std::string raw_name = prefix.empty() ? name_part : (prefix + "/" + name_part);

    uint64_t member_size = 0;
    if (!ParseOctalField(block_.data() + 124, 12, member_size)) {
      err = "Invalid tar member size";
      return false;
    }
    if (is_dir && member_size != 0) {
      err = "Directory tar entry must have zero size";
      return false;
    }
    if (member_size > kMaxSingleFileBytes) {
      err = "Archive member exceeds per-file size limit (64 MiB)";
      return false;
    }
    if (total_file_bytes_ + member_size > kMaxArchiveBytes) {
      err = "Archive exceeds total extraction limit (512 MiB)";
      return false;
    }
    if (seen_lower_.size() >= kMaxArchiveEntries) {
      err = "Archive exceeds entry count limit (20000)";
      return false;
    }

    std::string normalized;
    if (!ValidateArchiveMemberPath(raw_name, is_dir, normalized, err)) {
      return false;
    }
    std::string lower_key = ToAsciiLower(normalized);
    if (!seen_lower_.insert(lower_key).second) {
      err = "Duplicate or case-colliding archive member: " + normalized;
      return false;
    }

    total_file_bytes_ += member_size;

    std::wstring rel_wide;
    std::string rel_win = normalized;
    std::replace(rel_win.begin(), rel_win.end(), '/', '\\');
    if (!kinaiya::win::Utf8ToWide(rel_win, rel_wide)) {
      err = "Archive member path is not valid UTF-8";
      return false;
    }
    std::wstring target = dest_dir_;
    if (!target.empty() && target.back() != L'\\') target.push_back(L'\\');
    target += rel_wide;

    if (is_dir) {
      if (!CreateDirChainNoReparse(target)) {
        err = "Failed creating archive directory";
        return false;
      }
      state_ = State::kHeader;
      return true;
    }

    size_t slash = target.find_last_of(L'\\');
    if (slash == std::wstring::npos ||
        !CreateDirChainNoReparse(target.substr(0, slash))) {
      err = "Failed creating parent directory for archive member";
      return false;
    }

    HANDLE fh = ::CreateFileW(
        target.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_NEW,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
    if (fh == INVALID_HANDLE_VALUE) {
      err = "Failed creating extracted archive file";
      return false;
    }

    if (member_size == 0) {
      ::CloseHandle(fh);
      state_ = State::kHeader;
      return true;
    }

    current_file_ = fh;
    current_file_size_ = member_size;
    current_file_written_ = 0;
    state_ = State::kFileData;
    return true;
  }

  std::wstring dest_dir_;
  std::array<uint8_t, 512> block_{};
  size_t block_pos_ = 0;
  int zero_blocks_ = 0;
  bool done_end_of_archive_ = false;
  State state_ = State::kHeader;
  HANDLE current_file_ = INVALID_HANDLE_VALUE;
  uint64_t current_file_size_ = 0;
  uint64_t current_file_written_ = 0;
  size_t padding_remaining_ = 0;
  uint64_t total_file_bytes_ = 0;
  std::unordered_set<std::string> seen_lower_;
};

bool InflateMember(BitReader& br,
                   UstarExtractorSink& sink,
                   uint64_t& total_inflated,
                   uint32_t& member_crc,
                   uint32_t& member_size_mod32,
                   std::string& err) {
  static constexpr std::array<uint16_t, 29> kLenBase = {
      3,  4,  5,  6,  7,  8,  9,  10, 11,  13,  15,  17,  19,  23, 27,
      31, 35, 43, 51, 59, 67, 83, 99, 115, 131, 163, 195, 227, 258};
  static constexpr std::array<uint8_t, 29> kLenExtra = {
      0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2,
      2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0};
  static constexpr std::array<uint16_t, 30> kDistBase = {
      1,    2,    3,    4,    5,    7,     9,     13,    17,    25,
      33,   49,   65,   97,   129,  193,   257,   385,   513,   769,
      1025, 1537, 2049, 3073, 4097, 6145,  8193,  12289, 16385, 24577};
  static constexpr std::array<uint8_t, 30> kDistExtra = {
      0, 0, 0, 0, 1, 1, 2, 2,  3,  3,  4,  4,  5,  5,  6,
      6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13, 13};
  static constexpr std::array<uint8_t, 19> kCodeOrder = {
      16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15};

  std::vector<uint8_t> window(32768, 0);
  size_t win_pos = 0;
  uint64_t member_total = 0;
  std::vector<uint8_t> out_batch;
  out_batch.reserve(65536);

  auto flush_batch = [&]() -> bool {
    if (out_batch.empty()) return true;
    member_crc = UpdateCrc32(member_crc, out_batch.data(), out_batch.size());
    if (!sink.Feed(out_batch.data(), out_batch.size(), err)) {
      return false;
    }
    out_batch.clear();
    return true;
  };

  auto emit_byte = [&](uint8_t b) -> bool {
    if (total_inflated >= kMaxGzipInflatedBytes) {
      err = "Gzip decompression bound exceeded";
      return false;
    }
    ++total_inflated;
    ++member_total;
    window[win_pos] = b;
    win_pos = (win_pos + 1) & 32767u;
    out_batch.push_back(b);
    if (out_batch.size() >= 65536u) {
      return flush_batch();
    }
    return true;
  };

  uint32_t bfinal = 0;
  do {
    uint32_t btype = 0;
    if (!br.ReadBits(1, bfinal) || !br.ReadBits(2, btype)) {
      err = "Truncated deflate stream";
      return false;
    }
    if (btype == 3) {
      err = "Invalid deflate block type 3";
      return false;
    }
    if (btype == 0) {
      uint8_t hdr[4]{};
      if (!br.ReadAlignedBytes(hdr, 4)) {
        err = "Truncated uncompressed deflate block";
        return false;
      }
      uint16_t len = static_cast<uint16_t>(hdr[0]) | (static_cast<uint16_t>(hdr[1]) << 8);
      uint16_t nlen = static_cast<uint16_t>(hdr[2]) | (static_cast<uint16_t>(hdr[3]) << 8);
      if (len != static_cast<uint16_t>(~nlen)) {
        err = "Invalid uncompressed deflate block length check";
        return false;
      }
      if (len > 0) {
        std::vector<uint8_t> raw(len);
        if (!br.ReadAlignedBytes(raw.data(), len)) {
          err = "Truncated uncompressed deflate payload";
          return false;
        }
        for (uint8_t b : raw) {
          if (!emit_byte(b)) return false;
        }
      }
      continue;
    }

    HuffmanTree dyn_lit;
    HuffmanTree dyn_dist;
    const HuffmanTree* lit_tree = &FixedLitLenTree();
    const HuffmanTree* dist_tree = &FixedDistTree();

    if (btype == 2) {
      uint32_t hlit_r = 0, hdist_r = 0, hclen_r = 0;
      if (!br.ReadBits(5, hlit_r) || !br.ReadBits(5, hdist_r) || !br.ReadBits(4, hclen_r)) {
        err = "Truncated dynamic Huffman header";
        return false;
      }
      int hlit = static_cast<int>(hlit_r) + 257;
      int hdist = static_cast<int>(hdist_r) + 1;
      int hclen = static_cast<int>(hclen_r) + 4;
      if (hlit > 286 || hdist > 30) {
        err = "Invalid dynamic Huffman table counts";
        return false;
      }
      std::array<uint8_t, 19> cl_lengths{};
      for (int i = 0; i < hclen; ++i) {
        uint32_t v = 0;
        if (!br.ReadBits(3, v)) {
          err = "Truncated dynamic code-length table";
          return false;
        }
        cl_lengths[kCodeOrder[i]] = static_cast<uint8_t>(v);
      }
      HuffmanTree cl_tree;
      if (!cl_tree.Build(cl_lengths.data(), 19)) {
        err = "Invalid dynamic code-length Huffman tree";
        return false;
      }
      std::vector<uint8_t> lengths(static_cast<size_t>(hlit + hdist), 0);
      int idx = 0;
      while (idx < hlit + hdist) {
        uint16_t sym = 0;
        if (!cl_tree.Decode(br, sym)) {
          err = "Failed decoding dynamic Huffman code lengths";
          return false;
        }
        if (sym < 16) {
          lengths[idx++] = static_cast<uint8_t>(sym);
        } else {
          int repeat = 0;
          uint8_t val = 0;
          uint32_t extra = 0;
          if (sym == 16) {
            if (idx == 0 || !br.ReadBits(2, extra)) {
              err = "Invalid repeat code 16 in dynamic Huffman tree";
              return false;
            }
            val = lengths[idx - 1];
            repeat = 3 + static_cast<int>(extra);
          } else if (sym == 17) {
            if (!br.ReadBits(3, extra)) {
              err = "Truncated repeat code 17 in dynamic Huffman tree";
              return false;
            }
            repeat = 3 + static_cast<int>(extra);
          } else {
            if (!br.ReadBits(7, extra)) {
              err = "Truncated repeat code 18 in dynamic Huffman tree";
              return false;
            }
            repeat = 11 + static_cast<int>(extra);
          }
          if (idx + repeat > hlit + hdist) {
            err = "Dynamic Huffman code lengths overflow";
            return false;
          }
          for (int k = 0; k < repeat; ++k) {
            lengths[idx++] = val;
          }
        }
      }
      if (lengths[256] == 0) {
        err = "Dynamic Huffman tree missing end-of-block symbol";
        return false;
      }
      if (!dyn_lit.Build(lengths.data(), hlit) ||
          !dyn_dist.Build(lengths.data() + hlit, hdist)) {
        err = "Invalid dynamic literal/distance Huffman tree";
        return false;
      }
      lit_tree = &dyn_lit;
      dist_tree = &dyn_dist;
    }

    while (true) {
      uint16_t sym = 0;
      if (!lit_tree->Decode(br, sym)) {
        err = "Failed decoding deflate symbol";
        return false;
      }
      if (sym < 256) {
        if (!emit_byte(static_cast<uint8_t>(sym))) return false;
      } else if (sym == 256) {
        break;
      } else {
        if (sym > 285) {
          err = "Invalid deflate length symbol";
          return false;
        }
        uint16_t len_idx = sym - 257;
        uint32_t extra_len = 0;
        if (!br.ReadBits(kLenExtra[len_idx], extra_len)) {
          err = "Truncated deflate length extra bits";
          return false;
        }
        uint32_t match_len = kLenBase[len_idx] + extra_len;

        uint16_t dsym = 0;
        if (!dist_tree->Decode(br, dsym) || dsym >= 30) {
          err = "Invalid deflate distance symbol";
          return false;
        }
        uint32_t extra_dist = 0;
        if (!br.ReadBits(kDistExtra[dsym], extra_dist)) {
          err = "Truncated deflate distance extra bits";
          return false;
        }
        uint32_t dist = kDistBase[dsym] + extra_dist;
        if (dist == 0 || dist > member_total || dist > 32768u) {
          err = "Invalid deflate back-reference distance";
          return false;
        }
        for (uint32_t k = 0; k < match_len; ++k) {
          uint8_t b = window[(win_pos + 32768u - dist) & 32767u];
          if (!emit_byte(b)) return false;
        }
      }
    }
  } while (bfinal == 0);

  if (!flush_batch()) return false;
  member_size_mod32 = static_cast<uint32_t>(member_total & 0xFFFFFFFFULL);
  return true;
}

bool ReadGzipHeader(FileByteReader& reader, std::string& err) {
  std::vector<uint8_t> hdr_bytes;
  uint8_t fixed[10]{};
  if (!reader.ReadBytes(fixed, 10)) {
    err = "Invalid or truncated gzip header";
    return false;
  }
  if (fixed[0] != 0x1Fu || fixed[1] != 0x8Bu || fixed[2] != 0x08u) {
    err = "Invalid gzip magic or compression method";
    return false;
  }
  uint8_t flg = fixed[3];
  if ((flg & 0xE0u) != 0) {
    err = "Unsupported reserved gzip header flags";
    return false;
  }
  hdr_bytes.insert(hdr_bytes.end(), fixed, fixed + 10);

  if (flg & 0x04u) {  // FEXTRA
    uint8_t xl[2]{};
    if (!reader.ReadBytes(xl, 2)) {
      err = "Truncated gzip FEXTRA length";
      return false;
    }
    hdr_bytes.push_back(xl[0]);
    hdr_bytes.push_back(xl[1]);
    uint16_t xlen = static_cast<uint16_t>(xl[0]) | (static_cast<uint16_t>(xl[1]) << 8);
    if (xlen > 0) {
      std::vector<uint8_t> ex(xlen);
      if (!reader.ReadBytes(ex.data(), xlen)) {
        err = "Truncated gzip FEXTRA payload";
        return false;
      }
      hdr_bytes.insert(hdr_bytes.end(), ex.begin(), ex.end());
    }
  }

  auto skip_zstr = [&](const char* label) -> bool {
    size_t count = 0;
    while (true) {
      uint8_t c = 0;
      if (!reader.ReadByte(c)) {
        err = std::string("Truncated gzip ") + label;
        return false;
      }
      hdr_bytes.push_back(c);
      if (c == 0) return true;
      if (++count > 4096) {
        err = std::string("Oversized gzip ") + label;
        return false;
      }
    }
  };

  if ((flg & 0x08u) && !skip_zstr("FNAME")) return false;
  if ((flg & 0x10u) && !skip_zstr("FCOMMENT")) return false;
  if (flg & 0x02u) {  // FHCRC
    uint8_t crc_bytes[2]{};
    if (!reader.ReadBytes(crc_bytes, 2)) {
      err = "Truncated gzip FHCRC";
      return false;
    }
    uint16_t expected_hcrc =
        static_cast<uint16_t>(crc_bytes[0]) | (static_cast<uint16_t>(crc_bytes[1]) << 8);
    uint16_t actual_hcrc =
        static_cast<uint16_t>(UpdateCrc32(0, hdr_bytes.data(), hdr_bytes.size()) & 0xFFFFu);
    if (actual_hcrc != expected_hcrc) {
      err = "Gzip header CRC16 mismatch";
      return false;
    }
  }
  return true;
}

uint32_t ReadLe32(const uint8_t* p) {
  return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
         (static_cast<uint32_t>(p[2]) << 16) | (static_cast<uint32_t>(p[3]) << 24);
}

bool FileExistsNoReparse(const std::wstring& path) {
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 &&
         (attrs & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
}

bool DirExistsNoReparse(const std::wstring& path) {
  DWORD attrs = ::GetFileAttributesW(path.c_str());
  if (attrs == INVALID_FILE_ATTRIBUTES) return false;
  return (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0 &&
         (attrs & FILE_ATTRIBUTE_REPARSE_POINT) == 0;
}

}  // namespace

bool ValidateArchiveMemberPath(const std::string& raw_name,
                               bool is_dir,
                               std::string& normalized_out,
                               std::string& error_out) {
  normalized_out.clear();
  if (raw_name.empty() || raw_name.size() > 512) {
    error_out = "Empty or oversized archive member path";
    return false;
  }
  for (unsigned char c : raw_name) {
    if (c < 32 || c == 127) {
      error_out = "Archive member contains control characters";
      return false;
    }
    if (c == '\\' || c == ':') {
      error_out = "Archive member contains unsafe separator or ADS colon";
      return false;
    }
  }
  if (raw_name.front() == '/') {
    error_out = "Archive member uses absolute path";
    return false;
  }
  std::string trimmed = raw_name;
  if (is_dir && !trimmed.empty() && trimmed.back() == '/') {
    trimmed.pop_back();
  } else if (!is_dir && trimmed.back() == '/') {
    error_out = "Regular file archive member ends with '/'";
    return false;
  }
  if (trimmed.empty()) {
    error_out = "Empty archive member path";
    return false;
  }
  // Reject leading "./", internal "//", or trailing "/."
  size_t pos = 0;
  while (pos <= trimmed.size()) {
    size_t slash = trimmed.find('/', pos);
    std::string_view seg = (slash == std::string::npos)
                               ? std::string_view(trimmed).substr(pos)
                               : std::string_view(trimmed).substr(pos, slash - pos);
    if (seg.empty() || seg == "." || seg == "..") {
      error_out = "Archive member contains empty, '.', or '..' path segment";
      return false;
    }
    if (seg.back() == ' ' || seg.back() == '.') {
      error_out = "Archive member segment ends with trailing space or dot";
      return false;
    }
    if (IsDosReservedName(seg)) {
      error_out = "Archive member uses DOS reserved device name";
      return false;
    }
    if (slash == std::string::npos) break;
    pos = slash + 1;
  }
  normalized_out = std::move(trimmed);
  return true;
}

ArchiveExtractResult ExtractVerifiedSourceTarGz(const std::wstring& archive_path,
                                                const std::wstring& dest_dir) {
  ArchiveExtractResult res;
  if (archive_path.empty() || dest_dir.empty()) {
    res.error = "Archive path and destination directory are required";
    return res;
  }

  HANDLE h = ::CreateFileW(
      archive_path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr,
      OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if (h == INVALID_HANDLE_VALUE) {
    res.error = "Failed opening verified source archive";
    return res;
  }

  FILE_ATTRIBUTE_TAG_INFO tag_info{};
  if (!::GetFileInformationByHandleEx(h, FileAttributeTagInfo, &tag_info, sizeof(tag_info)) ||
      (tag_info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 ||
      (tag_info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0) {
    ::CloseHandle(h);
    res.error = "Archive path cannot be a directory or reparse point";
    return res;
  }

  if (!CreateDirChainNoReparse(dest_dir)) {
    ::CloseHandle(h);
    res.error = "Failed creating bootstrap extraction directory";
    return res;
  }

  FileByteReader reader(h);
  UstarExtractorSink sink(dest_dir);
  uint64_t total_inflated = 0;
  bool parsed_any_member = false;
  std::string err;

  while (!reader.IsEof()) {
    if (!ReadGzipHeader(reader, err)) {
      ::CloseHandle(h);
      res.error = std::move(err);
      return res;
    }
    parsed_any_member = true;
    BitReader br(reader);
    uint32_t member_crc = 0;
    uint32_t member_isize = 0;
    if (!InflateMember(br, sink, total_inflated, member_crc, member_isize, err)) {
      ::CloseHandle(h);
      res.error = std::move(err);
      return res;
    }
    uint8_t trailer[8]{};
    if (!br.ReadAlignedBytes(trailer, 8)) {
      ::CloseHandle(h);
      res.error = "Truncated gzip trailer";
      return res;
    }
    uint32_t expected_crc = ReadLe32(trailer);
    uint32_t expected_isize = ReadLe32(trailer + 4);
    if (member_crc != expected_crc || member_isize != expected_isize) {
      ::CloseHandle(h);
      res.error = "Gzip CRC-32 or ISIZE trailer mismatch";
      return res;
    }
  }

  ::CloseHandle(h);
  if (reader.io_error() || !parsed_any_member) {
    res.error = "Empty or unreadable gzip archive";
    return res;
  }
  if (!sink.Finish(err)) {
    res.error = std::move(err);
    return res;
  }

  // Locate single source root containing pyproject.toml and requirements-runtime.lock.
  std::wstring source_root;
  if (FileExistsNoReparse(dest_dir + L"\\pyproject.toml") &&
      FileExistsNoReparse(dest_dir + L"\\requirements-runtime.lock")) {
    source_root = dest_dir;
  } else {
    WIN32_FIND_DATAW ffd{};
    HANDLE fh = ::FindFirstFileW((dest_dir + L"\\*").c_str(), &ffd);
    if (fh == INVALID_HANDLE_VALUE) {
      res.error = "Failed scanning extracted bootstrap directory";
      return res;
    }
    std::vector<std::wstring> children;
    do {
      if (std::wcscmp(ffd.cFileName, L".") == 0 || std::wcscmp(ffd.cFileName, L"..") == 0) {
        continue;
      }
      children.push_back(dest_dir + L"\\" + ffd.cFileName);
    } while (::FindNextFileW(fh, &ffd));
    ::FindClose(fh);

    if (children.size() != 1 || !DirExistsNoReparse(children[0]) ||
        !FileExistsNoReparse(children[0] + L"\\pyproject.toml") ||
        !FileExistsNoReparse(children[0] + L"\\requirements-runtime.lock")) {
      res.error = "Bootstrap archive must contain pyproject.toml and requirements-runtime.lock";
      return res;
    }
    source_root = children[0];
  }

  res.ok = true;
  res.source_root = std::move(source_root);
  res.entry_count = sink.entry_count();
  res.total_file_bytes = sink.total_file_bytes();
  res.total_inflated_bytes = total_inflated;
  return res;
}

}  // namespace kinaiya::setup

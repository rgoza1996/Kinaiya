#include "kinaiya_audio_core.h"
#include "kinaiya_device_credential.h"
#include "kinaiya_distribution.h"
#include "kinaiya_host_bridge.h"
#include "kinaiya_presentation_storage.h"
#include "kinaiya_win_security.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <aclapi.h>
#include <sddl.h>

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <string>
#include <thread>
#include <vector>

namespace fs = std::filesystem;
using namespace kinaiya::win;
using namespace kinaiya::audio;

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
    if (n == 0 || n >= MAX_PATH) {
      std::cerr << "GetTempPathW failed\n";
      std::abort();
    }
    path = std::wstring(temp_root) + L"kinaiya_cpp_test_" +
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

uint32_t ReadLe32(const uint8_t* p) {
  return static_cast<uint32_t>(p[0]) | (static_cast<uint32_t>(p[1]) << 8) |
         (static_cast<uint32_t>(p[2]) << 16) |
         (static_cast<uint32_t>(p[3]) << 24);
}

uint16_t ReadLe16(const uint8_t* p) {
  return static_cast<uint16_t>(p[0]) | (static_cast<uint16_t>(p[1]) << 8);
}

void TestDeviceCredentialDpapiAndAcls() {
  TempDirGuard dir(L"cred");
  KinaiyaDeviceCredentialStore store(dir.path);

  auto initial = store.Read();
  CHECK(initial.ok);
  CHECK(!initial.value.has_value());

  const std::string payload =
      R"({"version":1,"session_url":"https://127.0.0.1:8760","credential":"kny_refr_0123456789abcdef0123456789abcdef"})";
  CHECK(store.Write(payload));

  // Verify on-disk file is encrypted (not plaintext) and owner-only protected.
  const std::wstring file_path = store.CredentialFilePath();
  CHECK(VerifyPathOwnerOnly(dir.path, true));
  CHECK(VerifyPathOwnerOnly(file_path, false));

  // Independently inspect GetSecurityInfo on the credential file to confirm
  // SE_DACL_PROTECTED and zero Everyone/Users/ALL APPLICATION PACKAGES ACEs.
  {
    HANDLE fh = ::CreateFileW(file_path.c_str(), READ_CONTROL,
                              FILE_SHARE_READ | FILE_SHARE_WRITE |
                                  FILE_SHARE_DELETE,
                              nullptr, OPEN_EXISTING,
                              FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
    CHECK(fh != INVALID_HANDLE_VALUE);
    if (fh != INVALID_HANDLE_VALUE) {
      PSID owner_sid = nullptr;
      PACL dacl = nullptr;
      PSECURITY_DESCRIPTOR sd = nullptr;
      CHECK(::GetSecurityInfo(fh, SE_FILE_OBJECT,
                              OWNER_SECURITY_INFORMATION |
                                  DACL_SECURITY_INFORMATION,
                              &owner_sid, nullptr, &dacl, nullptr,
                              &sd) == ERROR_SUCCESS);
      if (sd != nullptr) {
        SECURITY_DESCRIPTOR_CONTROL ctrl = 0;
        DWORD rev = 0;
        CHECK(::GetSecurityDescriptorControl(sd, &ctrl, &rev) == TRUE);
        CHECK((ctrl & SE_DACL_PRESENT) != 0);
        CHECK((ctrl & SE_DACL_PROTECTED) != 0);
        std::vector<uint8_t> cur_sid;
        CHECK(GetCurrentUserSidBytes(cur_sid));
        CHECK(owner_sid != nullptr && !cur_sid.empty() &&
              ::EqualSid(owner_sid, cur_sid.data()));
        ACL_SIZE_INFORMATION info{};
        CHECK(dacl != nullptr &&
              ::GetAclInformation(dacl, &info, sizeof(info),
                                  AclSizeInformation));
        CHECK(info.AceCount == 1);
        ::LocalFree(sd);
      }
      ::CloseHandle(fh);
    }
  }

  {
    std::ifstream ifs(fs::path(file_path), std::ios::binary);
    std::string raw_on_disk((std::istreambuf_iterator<char>(ifs)),
                            std::istreambuf_iterator<char>());
    CHECK(!raw_on_disk.empty());
    CHECK(raw_on_disk.find("kny_refr_") == std::string::npos);
  }

  auto read_back = store.Read();
  CHECK(read_back.ok);
  CHECK(read_back.value.has_value());
  CHECK(*read_back.value == payload);

  // Tamper test: granting Everyone access must cause fail-closed rejection.
  {
    PSID everyone_sid = nullptr;
    CHECK(::ConvertStringSidToSidW(L"S-1-1-0", &everyone_sid));
    EXPLICIT_ACCESSW ea{};
    ea.grfAccessPermissions = GENERIC_READ;
    ea.grfAccessMode = GRANT_ACCESS;
    ea.grfInheritance = NO_INHERITANCE;
    ea.Trustee.TrusteeForm = TRUSTEE_IS_SID;
    ea.Trustee.TrusteeType = TRUSTEE_IS_WELL_KNOWN_GROUP;
    ea.Trustee.ptstrName = reinterpret_cast<LPWSTR>(everyone_sid);
    PACL new_dacl = nullptr;
    CHECK(::SetEntriesInAclW(1, &ea, nullptr, &new_dacl) == ERROR_SUCCESS);
    CHECK(::SetNamedSecurityInfoW(const_cast<LPWSTR>(file_path.c_str()),
                                  SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                                  nullptr, nullptr, new_dacl,
                                  nullptr) == ERROR_SUCCESS);
    ::LocalFree(new_dacl);
    ::LocalFree(everyone_sid);

    CHECK(!VerifyPathOwnerOnly(file_path, false));
    auto tampered = store.Read();
    CHECK(!tampered.ok);
    CHECK(!tampered.value.has_value());
  }

  // Exact 8192-byte limit succeeds; 8193 bytes fails.
  const std::string max_val(kDeviceCredentialMaxBytes, 'a');
  CHECK(store.Write(max_val));
  auto max_read = store.Read();
  CHECK(max_read.ok && max_read.value == max_val);

  const std::string over_val(kDeviceCredentialMaxBytes + 1, 'a');
  CHECK(!store.Write(over_val));

  // Invalid UTF-8 rejected.
  const std::string bad_utf8("\xED\xA0\x80", 3);
  CHECK(!store.Write(bad_utf8));

  // Clear deletes file cleanly.
  CHECK(store.Clear());
  CHECK(::GetFileAttributesW(file_path.c_str()) == INVALID_FILE_ATTRIBUTES);
  auto after_clear = store.Read();
  CHECK(after_clear.ok);
  CHECK(!after_clear.value.has_value());
}

void TestPresentationStorage() {
  TempDirGuard dir(L"pres");
  KinaiyaPresentationStore store(dir.path);

  auto missing = store.Read();
  CHECK(missing.status == PresentationStatus::kOk);
  CHECK(!missing.snapshot.has_value());

  const std::string snap = "{\"name\":\"Moon \xF0\x9F\x8C\x99 caf\xC3\xA9\"}";
  CHECK(store.Write(snap) == PresentationStatus::kOk);
  CHECK(VerifyPathOwnerOnly(store.SnapshotFilePath(), false));

  auto loaded = store.Read();
  CHECK(loaded.status == PresentationStatus::kOk);
  CHECK(loaded.snapshot == snap);

  // Invalid UTF-8 rejected.
  const std::string bad_utf8("\xFF\xFE", 2);
  CHECK(store.Write(bad_utf8) == PresentationStatus::kInvalid);

  // 13 MiB + 1 rejected; exact 13 MiB accepted.
  std::string over(kPresentationMaxBytes + 1, 'x');
  CHECK(store.Write(over) == PresentationStatus::kInvalid);

  std::string exact(kPresentationMaxBytes, 'y');
  CHECK(store.Write(exact) == PresentationStatus::kOk);
  auto loaded_exact = store.Read();
  CHECK(loaded_exact.status == PresentationStatus::kOk);
  CHECK(loaded_exact.snapshot.has_value());
  CHECK(loaded_exact.snapshot->size() == kPresentationMaxBytes);
}

void TestOfficialReleaseUrlValidation() {
  CHECK(IsOfficialReleaseUrl(
      "https://github.com/rgoza1996/Kinaiya/releases/tag/v0.1.0"));
  CHECK(IsOfficialReleaseUrl(
      "https://github.com/rgoza1996/Kinaiya/releases/tag/v12.34.56"));
  CHECK(IsOfficialReleaseUrl(
      "https://github.com/rgoza1996/Kinaiya/releases/tag/nightly-5-a006c612f9a8"));

  const char* rejected[] = {
      "",
      "http://github.com/rgoza1996/Kinaiya/releases/tag/v1.2.3",
      "file:///C:/Windows/System32/calc.exe",
      "https://evil.example/rgoza1996/Kinaiya/releases/tag/v1.2.3",
      "https://github.com/someone/Kinaiya/releases/tag/v1.2.3",
      "https://github.com/rgoza1996/Kinaiya/releases/latest",
      "https://github.com/rgoza1996/Kinaiya/releases/download/v1.2.3/app.exe",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/v1.2.3-alpha",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/v01.2.3",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/v1.2.3/",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/v1.2.3?x=1",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/v1.2.3#frag",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/nightly-5-a006c612f9a8/../../evil",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/nightly-0-a006c612f9a8",
      "https://github.com/rgoza1996/Kinaiya/releases/tag/nightly-5-A006C612F9A8",
  };
  for (const char* url : rejected) {
    CHECK(!IsOfficialReleaseUrl(url));
  }
}

void TestWavFramingAndResampling() {
  std::vector<uint8_t> wav;
  CHECK(!BuildMono16kPcm16Wav({}, wav));
  CHECK(!BuildMono16kPcm16Wav(std::vector<int16_t>(kMaxClipSamples + 1, 0), wav));

  std::vector<int16_t> samples = {0, 8192, -16384, 32767};
  CHECK(BuildMono16kPcm16Wav(samples, wav));
  CHECK(wav.size() == 44 + samples.size() * 2);
  CHECK(std::memcmp(wav.data(), "RIFF", 4) == 0);
  CHECK(ReadLe32(wav.data() + 4) == 36 + samples.size() * 2);
  CHECK(std::memcmp(wav.data() + 8, "WAVE", 4) == 0);
  CHECK(std::memcmp(wav.data() + 12, "fmt ", 4) == 0);
  CHECK(ReadLe32(wav.data() + 16) == 16);
  CHECK(ReadLe16(wav.data() + 20) == 1);      // PCM
  CHECK(ReadLe16(wav.data() + 22) == 1);      // Mono
  CHECK(ReadLe32(wav.data() + 24) == 16000);  // 16kHz
  CHECK(ReadLe32(wav.data() + 28) == 32000);  // Byte rate
  CHECK(ReadLe16(wav.data() + 32) == 2);      // Block align
  CHECK(ReadLe16(wav.data() + 34) == 16);     // Bits
  CHECK(std::memcmp(wav.data() + 36, "data", 4) == 0);
  CHECK(ReadLe32(wav.data() + 40) == samples.size() * 2);

  // 48kHz stereo float32 -> 16kHz mono PCM16 (480 frames -> 160 frames).
  std::vector<float> stereo48k(480 * 2, 0.5f);
  std::vector<int16_t> mono16k;
  CHECK(ResampleInterleavedToMono16k(
      reinterpret_cast<const uint8_t*>(stereo48k.data()), 480, 48000, 2, true,
      32, mono16k));
  CHECK(mono16k.size() == 160);
  CHECK(mono16k[0] > 16000 && mono16k[0] < 16600);

  // 24kHz mono PCM16 -> 48kHz stereo float32 (100 frames -> 200 frames).
  std::vector<int16_t> mono24k(100, 16384);
  std::vector<uint8_t> render_out;
  CHECK(ResampleMono16ToRenderFormat(mono24k.data(), mono24k.size(), 24000,
                                     48000, 2, true, 32, render_out));
  CHECK(render_out.size() == 200 * 2 * sizeof(float));
}

void TestIncrementalPcmFifo() {
  IncrementalPcmFifo fifo;
  auto init_state = fifo.State(false, false);
  CHECK(!init_state.capture_epoch.has_value());
  CHECK(init_state.next_sequence == 1);

  fifo.Reset(10);
  std::vector<int16_t> chunk(5, 100);
  fifo.PushSamples(chunk.data(), chunk.size());

  auto state = fifo.State(true, false);
  CHECK(state.capture_epoch == 10);
  CHECK(state.buffered_samples == 5);
  CHECK(state.received_samples == 5);
  CHECK(state.sample_offset == 0);
  CHECK(state.next_sequence == 1);
  CHECK(state.active);

  auto pkt = fifo.Peek(true);
  CHECK(pkt.has_value());
  CHECK(pkt->capture_epoch == 10);
  CHECK(pkt->sequence == 1);
  CHECK(pkt->sample_count == 5);
  CHECK(pkt->user_speaking);

  // Pinned Peek: appending more samples while a packet is pending must still
  // return the exact pinned packet (sample_count == 5), and Rotate must refuse.
  std::vector<int16_t> extra(3, 200);
  fifo.PushSamples(extra.data(), extra.size());
  auto pinned_again = fifo.Peek(false);
  CHECK(pinned_again.has_value());
  CHECK(pinned_again->sample_count == 5);
  CHECK(pinned_again->pcm16_base64 == pkt->pcm16_base64);
  CHECK(!fifo.Rotate({10, 1, 0}, 11).has_value());

  // Partial or mismatched acknowledge is refused; exact acknowledge succeeds
  // and is idempotent for the last-acknowledged packet.
  CHECK(!fifo.Acknowledge(10, 1, 0, 2));
  CHECK(fifo.Acknowledge(10, 1, 0, 5));
  CHECK(fifo.Acknowledge(10, 1, 0, 5));
  auto after_ack = fifo.State(true, false);
  CHECK(after_ack.buffered_samples == 3);
  CHECK(after_ack.sample_offset == 5);
  CHECK(after_ack.next_sequence == 2);

  IncrementalPcmBoundaryData expected{10, 2, 5};
  auto rot = fifo.Rotate(expected, 11);
  CHECK(rot.has_value());
  CHECK(rot->capture_epoch == 11);
  // Idempotent Rotate replay returns identical receipt without advancing epoch.
  auto rot_replay = fifo.Rotate(expected, 12);
  CHECK(rot_replay.has_value());
  CHECK(rot_replay->capture_epoch == 11);

  auto after_rot = fifo.State(true, false);
  CHECK(after_rot.capture_epoch == 11);
  CHECK(after_rot.buffered_samples == 3);
  CHECK(after_rot.received_samples == 3);
  CHECK(after_rot.sample_offset == 0);
  CHECK(after_rot.next_sequence == 1);

  // Sequence limit fault on Peek when sequence exceeds kMaxIncrementalSequence.
  IncrementalPcmFifo seq_fifo;
  seq_fifo.Reset(20);
  for (uint64_t s = 1; s <= kMaxIncrementalSequence; ++s) {
    int16_t one = 7;
    seq_fifo.PushSamples(&one, 1);
    auto p = seq_fifo.Peek(false);
    CHECK(p.has_value());
    CHECK(seq_fifo.Acknowledge(20, static_cast<int64_t>(s),
                               static_cast<int64_t>(s - 1), 1));
    if (s < kMaxIncrementalSequence && seq_fifo.State(true, false).buffered_samples == 0) {
      // keep received_samples < 960000 while reaching sequence 100000
    }
  }
  int16_t overflow_sample = 9;
  seq_fifo.PushSamples(&overflow_sample, 1);
  CHECK(!seq_fifo.Peek(false).has_value());
  auto seq_faulted = seq_fifo.State(true, false);
  CHECK(seq_faulted.fault == std::optional<std::string>("sequence_limit"));
  CHECK(!seq_faulted.active);

  // Exceeding 960000 samples triggers stream_limit fault.
  std::vector<int16_t> huge(kMaxIncrementalSamples, 0);
  fifo.PushSamples(huge.data(), huge.size());
  auto faulted = fifo.State(true, false);
  CHECK(faulted.fault == std::optional<std::string>("stream_limit"));
  CHECK(!faulted.active);
}

void TestPlaybackDrainStateMachine() {
  PlaybackDrainTracker tracker;
  CHECK(tracker.EvaluateDrain(0, 0, true) == DrainTransition::kIdle);

  tracker.StartNewGeneration();
  tracker.OnChunkEnqueued();
  CHECK(tracker.IsActive());
  // Unconverted chunk still pending => stays kPlaying even with 0 padding.
  CHECK(tracker.EvaluateDrain(0, 0, true) == DrainTransition::kPlaying);

  // Simulate multi-second clip (>100ms WASAPI buffer) with pre-latched baseline.
  tracker.OnChunkConverted(96000);
  tracker.SyncClockBaseline(1000, true);
  tracker.OnFramesWrittenToRenderBuffer(4800);
  CHECK(tracker.EvaluateDrain(0, 1000, true) == DrainTransition::kPlaying);
  tracker.OnFramesWrittenToRenderBuffer(91200);
  // Hardware buffer still has padding => stays kPlaying.
  CHECK(tracker.EvaluateDrain(960, 96040, true) == DrainTransition::kPlaying);
  // Padding is 0 but audio clock has only played 90000 of 96000 frames => kPlaying.
  CHECK(tracker.EvaluateDrain(0, 91000, true) == DrainTransition::kPlaying);
  // Clock catches up to baseline + 96000 frames and padding == 0 => kDrained!
  CHECK(tracker.EvaluateDrain(0, 97000, true) == DrainTransition::kDrained);
  CHECK(!tracker.IsActive());

  // Stop mid-playback transitions to kStopped.
  tracker.StartNewGeneration();
  tracker.OnChunkEnqueued();
  tracker.OnChunkConverted(1000);
  CHECK(tracker.MarkStopped() == DrainTransition::kStopped);
  CHECK(!tracker.IsActive());
}

void TestWasapiEngineSafetyInvariants() {
  KinaiyaWasapiAudioEngine engine;
  // Discovery must not arm microphone or advance epoch.
  std::vector<AudioEndpointInfo> inputs;
  std::vector<AudioEndpointInfo> outputs;
  engine.ListAudioInputs(inputs);
  engine.ListAudioOutputs(outputs);
  CHECK(engine.CaptureEpoch() == 0);
  CHECK(engine.BeginClip() == "not-armed");
  // Rotate when not armed must fail without mutating CaptureEpoch().
  CHECK(!engine.RotateIncrementalPcm({1, 1, 0}).has_value());
  CHECK(engine.CaptureEpoch() == 0);

  // Explicit nonexistent device ID must never silently fall back to default.
  CHECK(engine.SelectAudioInput("nonexistent-endpoint-id") == "unavailable");
  CHECK(engine.SelectAudioOutput("nonexistent-endpoint-id") == "unavailable");

  engine.StopArmed();
  engine.StopPlayback();
  engine.Dispose();
}

bool WriteOwnerTextFile(const std::wstring& path, const std::string& content) {
  return AtomicWriteOwnerOnlyBytes(
      path, reinterpret_cast<const uint8_t*>(content.data()), content.size());
}

bool GrantEveryoneRead(const std::wstring& path) {
  PSID everyone_sid = nullptr;
  if (!::ConvertStringSidToSidW(L"S-1-1-0", &everyone_sid)) return false;
  EXPLICIT_ACCESSW ea{};
  ea.grfAccessPermissions = GENERIC_READ;
  ea.grfAccessMode = GRANT_ACCESS;
  ea.grfInheritance = NO_INHERITANCE;
  ea.Trustee.TrusteeForm = TRUSTEE_IS_SID;
  ea.Trustee.TrusteeType = TRUSTEE_IS_WELL_KNOWN_GROUP;
  ea.Trustee.ptstrName = reinterpret_cast<LPWSTR>(everyone_sid);
  PACL new_dacl = nullptr;
  DWORD rc = ::SetEntriesInAclW(1, &ea, nullptr, &new_dacl);
  if (rc == ERROR_SUCCESS) {
    rc = ::SetNamedSecurityInfoW(
        const_cast<LPWSTR>(path.c_str()), SE_FILE_OBJECT,
        DACL_SECURITY_INFORMATION, nullptr, nullptr, new_dacl, nullptr);
  }
  if (new_dacl) ::LocalFree(new_dacl);
  ::LocalFree(everyone_sid);
  return rc == ERROR_SUCCESS;
}

std::string JsonEscapeWinPath(const std::wstring& wide) {
  std::string utf8;
  WideToUtf8(wide, utf8);
  std::string out;
  for (char c : utf8) {
    if (c == '\\') {
      out += "\\\\";
    } else if (c == '"') {
      out += "\\\"";
    } else {
      out.push_back(c);
    }
  }
  return out;
}

struct MockHttpServer {
  SOCKET listen_sock = INVALID_SOCKET;
  uint16_t port = 0;
  std::atomic<bool> stop{false};
  std::thread worker;
  std::string health_service = "session";
  bool saw_pairings_bearer = false;
  bool saw_redeem_with_auth = false;
  std::string last_pairings_body;
  std::string last_redeem_body;

  bool Start(std::string service_name = "session") {
    health_service = std::move(service_name);
    WSADATA wsa{};
    ::WSAStartup(MAKEWORD(2, 2), &wsa);
    listen_sock = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (listen_sock == INVALID_SOCKET) return false;
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = ::htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (::bind(listen_sock, reinterpret_cast<sockaddr*>(&addr),
               sizeof(addr)) != 0 ||
        ::listen(listen_sock, 16) != 0) {
      ::closesocket(listen_sock);
      listen_sock = INVALID_SOCKET;
      return false;
    }
    int len = sizeof(addr);
    ::getsockname(listen_sock, reinterpret_cast<sockaddr*>(&addr), &len);
    port = ::ntohs(addr.sin_port);
    worker = std::thread([this]() { Serve(); });
    return true;
  }

  void Stop() {
    stop.store(true);
    if (listen_sock != INVALID_SOCKET) {
      ::closesocket(listen_sock);
      listen_sock = INVALID_SOCKET;
    }
    if (worker.joinable()) worker.join();
  }

  ~MockHttpServer() { Stop(); }

  void Serve() {
    while (!stop.load()) {
      SOCKET client = ::accept(listen_sock, nullptr, nullptr);
      if (client == INVALID_SOCKET) break;
      std::string req;
      char buf[4096];
      int content_len = 0;
      size_t hdr_end = std::string::npos;
      while (req.size() < 65536) {
        int n = ::recv(client, buf, sizeof(buf), 0);
        if (n <= 0) break;
        req.append(buf, static_cast<size_t>(n));
        if (hdr_end == std::string::npos) {
          hdr_end = req.find("\r\n\r\n");
          if (hdr_end != std::string::npos) {
            std::string lower = req.substr(0, hdr_end);
            for (char& c : lower) {
              if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
            }
            auto cl_pos = lower.find("content-length:");
            if (cl_pos != std::string::npos) {
              content_len = std::atoi(lower.c_str() + cl_pos + 15);
            }
          }
        }
        if (hdr_end != std::string::npos &&
            req.size() >= hdr_end + 4 + static_cast<size_t>(content_len)) {
          break;
        }
      }
      if (hdr_end != std::string::npos) {
        std::string head = req.substr(0, hdr_end);
        std::string body =
            req.substr(hdr_end + 4, static_cast<size_t>(content_len));
        std::string head_lower = head;
        for (char& c : head_lower) {
          if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
        }
        std::string resp_body;
        if (head.rfind("GET /health", 0) == 0) {
          resp_body = "{\"service\":\"" + health_service +
                      "\",\"status\":\"ready\",\"routing_runtime_ready\":true}";
        } else if (head.rfind("POST /v1/owner/pairings/redeem", 0) == 0) {
          if (head_lower.find("\r\nauthorization:") != std::string::npos) {
            saw_redeem_with_auth = true;
          }
          last_redeem_body = body;
          resp_body =
              "{\"device_id\":\"0123456789abcdef0123456789abcdef\","
              "\"session_token\":\"kny_sess_mocksessiontoken0123456789ab\","
              "\"refresh_token\":\"kny_refr_0123456789abcdef0123456789abcdef\","
              "\"expires_at\":9999999999,\"refresh_expires_at\":9999999999}";
        } else if (head.rfind("POST /v1/owner/pairings", 0) == 0) {
          if (head.find("Authorization: Bearer owner_secret_token_at_least_24_chars_long") !=
              std::string::npos) {
            saw_pairings_bearer = true;
          }
          last_pairings_body = body;
          resp_body = "{\"pairing_code\":\"ABCD-2345\",\"expires_at\":9999999999}";
        } else {
          resp_body = "{}";
        }
        std::string resp =
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            "Connection: close\r\nContent-Length: " +
            std::to_string(resp_body.size()) + "\r\n\r\n" + resp_body;
        ::send(client, resp.data(), static_cast<int>(resp.size()), 0);
      }
      ::closesocket(client);
    }
  }
};

struct SyntheticLayoutFixture {
  TempDirGuard root;
  std::wstring install_dir;
  std::wstring data_dir;
  std::wstring config_dir;
  std::wstring config_path;
  std::wstring workspace_dir;
  std::wstring cache_dir;
  std::wstring bin_dir;
  std::wstring app_dir;
  std::wstring gen_dir;
  std::wstring source_dir;
  std::wstring setup_exe_path;

  explicit SyntheticLayoutFixture(const std::wstring& suffix) : root(suffix) {
    install_dir = root.path + L"\\install";
    data_dir = root.path + L"\\data";
    config_dir = root.path + L"\\config";
    config_path = config_dir + L"\\config.json";
    workspace_dir = root.path + L"\\workspace";
    cache_dir = root.path + L"\\cache";
    bin_dir = root.path + L"\\bin";
    app_dir = root.path + L"\\app";
    gen_dir = install_dir + L"\\generations\\0123456789abcdef0123456789abcdef";
    source_dir = gen_dir + L"\\source";
    setup_exe_path = install_dir + L"\\kinaiya-setup.exe";

    std::error_code ec;
    fs::create_directories(fs::path(install_dir), ec);
    fs::create_directories(fs::path(data_dir), ec);
    fs::create_directories(fs::path(config_dir), ec);
    fs::create_directories(fs::path(workspace_dir), ec);
    fs::create_directories(fs::path(cache_dir), ec);
    fs::create_directories(fs::path(bin_dir), ec);
    EnsureOwnerOnlyDirectory(app_dir);

    CHECK(WriteOwnerTextFile(config_dir + L"\\install-root.json",
                             "{\"install\":\"" + JsonEscapeWinPath(install_dir) + "\"}"));
    CHECK(WriteOwnerTextFile(install_dir + L"\\layout.json",
                             "{\"install\":\"" + JsonEscapeWinPath(install_dir) +
                                 "\",\"data\":\"" + JsonEscapeWinPath(data_dir) +
                                 "\",\"config\":\"" + JsonEscapeWinPath(config_path) +
                                 "\",\"workspace\":\"" + JsonEscapeWinPath(workspace_dir) +
                                 "\",\"cache\":\"" + JsonEscapeWinPath(cache_dir) +
                                 "\",\"bin\":\"" + JsonEscapeWinPath(bin_dir) + "\"}"));
    CHECK(WriteOwnerTextFile(
        install_dir + L"\\current.json",
        "{\"schema_version\":1,\"generation\":\"0123456789abcdef0123456789abcdef\"}"));
    CHECK(WriteOwnerTextFile(setup_exe_path, "MZ-dummy-setup-binary"));
    HANDLE fh = ::CreateFileW(setup_exe_path.c_str(), GENERIC_READ,
                              FILE_SHARE_READ, nullptr, OPEN_EXISTING,
                              FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
    CHECK(fh != INVALID_HANDLE_VALUE);
    std::string setup_sha;
    bool hashed =
        (fh != INVALID_HANDLE_VALUE) && ComputeFileSha256Hex(fh, setup_sha);
    if (fh != INVALID_HANDLE_VALUE) ::CloseHandle(fh);
    CHECK(hashed);
    CHECK(WriteOwnerTextFile(gen_dir + L"\\receipt.json",
                             "{\"source\":\"source\",\"setup_sha256\":\"" +
                                 setup_sha + "\"}"));
    fs::create_directories(fs::path(source_dir), ec);
  }
};

void TestHostBridgeLoopbackUrlValidation() {
  std::wstring host;
  uint16_t port = 0;
  bool is_https = false;
  std::string path;

  CHECK(IsLoopbackServiceUrl("http://127.0.0.1:8760", host, port, is_https, path));
  CHECK(port == 8760 && !is_https);
  CHECK(IsLoopbackServiceUrl("http://localhost:8761", host, port, is_https, path));
  CHECK(port == 8761);
  CHECK(IsLoopbackServiceUrl("https://[::1]:8762", host, port, is_https, path));
  CHECK(port == 8762 && is_https);
  CHECK(IsLoopbackServiceUrl("http://127.0.0.1:8760/api", host, port, is_https,
                             path));
  CHECK(path == "/api");

  const char* rejected[] = {
      "",
      "http://example.com:8760",
      "https://192.168.1.5:8760",
      "http://127.0.0.1",
      "http://user@127.0.0.1:8760",
      "http://127.0.0.1:8760?token=abc",
      "http://127.0.0.1:8760#frag",
      "http://127.0.0.1:8760/../etc",
      "http://127.0.0.1:0",
      "http://127.0.0.1:70000",
      "ftp://127.0.0.1:8760",
  };
  for (const char* bad : rejected) {
    CHECK(!IsLoopbackServiceUrl(bad, host, port, is_https, path));
  }
}

void TestHostBridgeInspectionAndOnboardingAcl() {
  SyntheticLayoutFixture fx(L"hb_inspect");
  WriteOwnerTextFile(
      fx.config_path,
      R"({"distribution":{"agent":true,"converse":false,"decisions":false},)"
      R"("providers":{"agent":{"kind":"lmstudio","base_url":"http://127.0.0.1:1234",)"
      R"("model":"test-model","allow_cloud":false,"api_key":"super-secret-must-never-leak"}}})");

  HostBridgeOptions opts;
  opts.kinaiya_root_override = fx.root.path;
  opts.app_data_override = fx.app_dir;
  KinaiyaHostBridge bridge(opts);

  auto insp = bridge.InspectInstallation();
  if (!insp.ok) {
    std::cerr << "InspectInstallation error: " << insp.error.code << " - "
              << insp.error.message << "\n";
  }
  CHECK(insp.ok);
  CHECK(insp.installed);
  CHECK(insp.configured);
  CHECK(insp.topology.agent);
  CHECK(!insp.topology.converse);
  CHECK(!insp.topology.decisions);
  CHECK(insp.topology.mode == "agent");
  CHECK(insp.ports.session == 8760);
  CHECK(insp.ports.agent == std::optional<int>(8761));
  CHECK(!insp.ports.converse.has_value());
  CHECK(!insp.ports.decisions.has_value());
  CHECK(!insp.onboarding_completed);
  CHECK(insp.providers.count("agent") == 1);
  CHECK(insp.providers["agent"].model == "test-model");

  // Onboarding persistence & tamper rejection.
  auto ob_res = bridge.CompleteOnboarding(true);
  CHECK(ob_res.ok && ob_res.completed);
  auto insp2 = bridge.InspectInstallation();
  CHECK(insp2.ok && insp2.onboarding_completed);

  const std::wstring ob_file = fx.app_dir + L"\\" + kDesktopOnboardingFileName;
  CHECK(GrantEveryoneRead(ob_file));
  auto insp_tampered_ob = bridge.InspectInstallation();
  CHECK(!insp_tampered_ob.onboarding_completed);
  CHECK(bridge.CompleteOnboarding(false).ok);
  CHECK(!bridge.InspectInstallation().onboarding_completed);

  // Tamper config.json ACL -> InspectInstallation must fail closed.
  CHECK(GrantEveryoneRead(fx.config_path));
  auto insp_tampered_cfg = bridge.InspectInstallation();
  CHECK(!insp_tampered_cfg.ok);
  CHECK(!insp_tampered_cfg.configured);
}

void TestHostBridgeLoopbackPairingAndDpapi() {
  MockHttpServer session_srv;
  CHECK(session_srv.Start("session"));

  SyntheticLayoutFixture fx(L"hb_pair");
  WriteOwnerTextFile(
      fx.config_path,
      "{\"session_port\":" + std::to_string(session_srv.port) +
          ",\"distribution\":{\"agent\":true,\"converse\":false,\"decisions\":false}}");
  WriteOwnerTextFile(
      fx.data_dir + L"\\service-tokens.json",
      R"({"owner":"owner_secret_token_at_least_24_chars_long","agent":"agent_token_at_least_24_chars_long","owner_epoch":1,"rotated_at":null})");

  HostBridgeOptions opts;
  opts.kinaiya_root_override = fx.root.path;
  opts.app_data_override = fx.app_dir;
  KinaiyaHostBridge bridge(opts);

  auto pair_res = bridge.PairLocalDesktop();
  CHECK(pair_res.ok);
  CHECK(pair_res.paired);
  CHECK(pair_res.device_id == "0123456789abcdef0123456789abcdef");
  CHECK(pair_res.session_url ==
        "http://127.0.0.1:" + std::to_string(session_srv.port));
  // Converse URL must always be valid & non-empty even when Converse is off.
  CHECK(pair_res.converse_url == "http://127.0.0.1:8762");
  CHECK(!pair_res.decisions_url.has_value());
  CHECK(session_srv.saw_pairings_bearer);
  CHECK(session_srv.last_pairings_body == "{}");
  CHECK(!session_srv.saw_redeem_with_auth);
  CHECK(session_srv.last_redeem_body.find("ABCD-2345") != std::string::npos);

  // Verify DPAPI credential file was written and contains refresh token (not owner).
  KinaiyaDeviceCredentialStore store(fx.app_dir);
  auto stored = store.Read();
  CHECK(stored.ok && stored.value.has_value());
  if (stored.value.has_value()) {
    CHECK(stored.value->find("kny_refr_0123456789abcdef0123456789abcdef") !=
          std::string::npos);
    CHECK(stored.value->find("http://127.0.0.1:8762") != std::string::npos);
    CHECK(stored.value->find("owner_secret_token") == std::string::npos);
  }

  // IssueOwnerPairingCode returns code + expiry + session_url without owner token.
  session_srv.saw_pairings_bearer = false;
  auto code_res = bridge.IssueOwnerPairingCode();
  CHECK(code_res.ok);
  CHECK(code_res.pairing_code == "ABCD-2345");
  CHECK(code_res.expires_at == 9999999999LL);
  CHECK(code_res.session_url ==
        "http://127.0.0.1:" + std::to_string(session_srv.port));
  CHECK(session_srv.saw_pairings_bearer);

  // Wrong /health service identity must fail BEFORE sending owner bearer.
  MockHttpServer fake_srv;
  CHECK(fake_srv.Start("not_session"));
  WriteOwnerTextFile(
      fx.config_path,
      "{\"session_port\":" + std::to_string(fake_srv.port) +
          ",\"distribution\":{\"agent\":true,\"converse\":false,\"decisions\":false}}");
  auto wrong_health = bridge.PairLocalDesktop();
  CHECK(!wrong_health.ok);
  CHECK(wrong_health.error.code == "session_unavailable");
  CHECK(!fake_srv.saw_pairings_bearer);
  auto wrong_code_health = bridge.IssueOwnerPairingCode();
  CHECK(!wrong_code_health.ok);
  CHECK(wrong_code_health.error.code == "session_unavailable");
  CHECK(!fake_srv.saw_pairings_bearer);

  // Tampered service-tokens.json ACL must fail closed.
  WriteOwnerTextFile(
      fx.config_path,
      "{\"session_port\":" + std::to_string(session_srv.port) +
          ",\"distribution\":{\"agent\":true,\"converse\":false,\"decisions\":false}}");
  CHECK(GrantEveryoneRead(fx.data_dir + L"\\service-tokens.json"));
  auto bad_acl = bridge.PairLocalDesktop();
  CHECK(!bad_acl.ok);
  CHECK(bad_acl.error.code == "tokens_unavailable");
  auto bad_code_acl = bridge.IssueOwnerPairingCode();
  CHECK(!bad_code_acl.ok);
  CHECK(bad_code_acl.error.code == "tokens_unavailable");
}

void TestHostBridgeExternalAttachAndWizardSecurity() {
  MockHttpServer sess_srv;
  MockHttpServer agent_srv;
  CHECK(sess_srv.Start("session"));
  CHECK(agent_srv.Start("agent"));

  SyntheticLayoutFixture fx(L"hb_attach");
  WriteOwnerTextFile(
      fx.config_path,
      "{\"session_port\":" + std::to_string(sess_srv.port) +
          ",\"agent_port\":" + std::to_string(agent_srv.port) +
          ",\"distribution\":{\"agent\":true,\"converse\":false,\"decisions\":false}}");

  HostBridgeOptions opts;
  opts.kinaiya_root_override = fx.root.path;
  opts.app_data_override = fx.app_dir;
  KinaiyaHostBridge bridge(opts);

  auto start_res = bridge.StartLocalHost(3000);
  CHECK(start_res.ok);
  CHECK(start_res.running);
  CHECK(start_res.external_owner);
  CHECK(!start_res.owned_by_desktop);
  CHECK(bridge.StopLocalHost());
  // External servers remain healthy after StopLocalHost.
  auto st_after = bridge.GetLocalHostStatus();
  CHECK(st_after.running);
  CHECK(st_after.external_owner);

  // Unrelated listener on session_port must be refused (never killed).
  SOCKET conflict_sock = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
  CHECK(conflict_sock != INVALID_SOCKET);
  sockaddr_in caddr{};
  caddr.sin_family = AF_INET;
  caddr.sin_addr.s_addr = ::htonl(INADDR_LOOPBACK);
  caddr.sin_port = 0;
  CHECK(::bind(conflict_sock, reinterpret_cast<sockaddr*>(&caddr),
               sizeof(caddr)) == 0);
  CHECK(::listen(conflict_sock, 4) == 0);
  int clen = sizeof(caddr);
  ::getsockname(conflict_sock, reinterpret_cast<sockaddr*>(&caddr), &clen);
  uint16_t conflict_port = ::ntohs(caddr.sin_port);
  WriteOwnerTextFile(
      fx.config_path,
      "{\"session_port\":" + std::to_string(conflict_port) +
          ",\"agent_port\":" + std::to_string(agent_srv.port) +
          ",\"distribution\":{\"agent\":true,\"converse\":false,\"decisions\":false}}");
  auto conflict_res = bridge.StartLocalHost(500);
  CHECK(!conflict_res.ok);
  CHECK(conflict_res.error.code == "host_start_failed");
  ::closesocket(conflict_sock);

  // Tampered kinaiya-setup.exe hash -> launchSetupWizard refuses.
  WriteOwnerTextFile(fx.setup_exe_path, "tampered-binary");
  auto wiz_bad_hash = bridge.LaunchSetupWizard("wizard");
  CHECK(!wiz_bad_hash.ok);
  CHECK(wiz_bad_hash.error.code == "setup_unverified");

  // Tampered kinaiya-setup.exe ACL -> launchSetupWizard refuses.
  CHECK(GrantEveryoneRead(fx.setup_exe_path));
  auto wiz_bad_acl = bridge.LaunchSetupWizard("wizard");
  CHECK(!wiz_bad_acl.ok);
  CHECK(wiz_bad_acl.error.code == "security_error");
}

}  // namespace

int main() {
  auto run = [](const char* name, void (*fn)()) {
    fn();
    std::cout << "[PASS] " << name << "\n" << std::flush;
  };
  run("TestDeviceCredentialDpapiAndAcls", TestDeviceCredentialDpapiAndAcls);
  run("TestPresentationStorage", TestPresentationStorage);
  run("TestOfficialReleaseUrlValidation", TestOfficialReleaseUrlValidation);
  run("TestWavFramingAndResampling", TestWavFramingAndResampling);
  run("TestIncrementalPcmFifo", TestIncrementalPcmFifo);
  run("TestPlaybackDrainStateMachine", TestPlaybackDrainStateMachine);
  run("TestWasapiEngineSafetyInvariants", TestWasapiEngineSafetyInvariants);
  run("TestHostBridgeLoopbackUrlValidation", TestHostBridgeLoopbackUrlValidation);
  run("TestHostBridgeInspectionAndOnboardingAcl",
      TestHostBridgeInspectionAndOnboardingAcl);
  run("TestHostBridgeLoopbackPairingAndDpapi",
      TestHostBridgeLoopbackPairingAndDpapi);
  run("TestHostBridgeExternalAttachAndWizardSecurity",
      TestHostBridgeExternalAttachAndWizardSecurity);

  if (g_failures != 0) {
    std::cerr << g_failures << " assertion(s) failed.\n";
    return 1;
  }
  std::cout << "All kinaiya_windows_tests passed.\n";
  return 0;
}

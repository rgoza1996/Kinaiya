#include "kinaiya_audio_core.h"

#include "kinaiya_win_security.h"

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <audioclient.h>
#include <mmdeviceapi.h>
#include <mmreg.h>
#include <objbase.h>
#include <propidl.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstring>
#include <deque>

namespace kinaiya::audio {

namespace {

constexpr CLSID kClsidMMDeviceEnumerator = {
    0xBCDE0395, 0xE52F, 0x467C, {0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E}};
constexpr IID kIidIMMDeviceEnumerator = {
    0xA95664D2, 0x9614, 0x4F35, {0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6}};
constexpr IID kIidIAudioClient = {
    0x1CB9AD4C, 0xDBFA, 0x4c32, {0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2}};
constexpr IID kIidIAudioCaptureClient = {
    0xC8ADBD64, 0xE71E, 0x48a0, {0xA4, 0xDE, 0x18, 0x5C, 0x39, 0x5C, 0xD3, 0x17}};
constexpr IID kIidIAudioRenderClient = {
    0xF294ACFC, 0x3146, 0x4483, {0xA7, 0xBF, 0xAD, 0xDC, 0xA7, 0xC2, 0x60, 0xE2}};
constexpr IID kIidIAudioClock = {
    0xCD63314F, 0x3BFA, 0x4c1b, {0x83, 0xA9, 0xBF, 0xE7, 0xD2, 0x24, 0x8D, 0x7B}};
constexpr IID kIidIMMNotificationClient = {
    0x7991EEC9, 0x7E89, 0x4D85, {0x83, 0x90, 0x6C, 0x70, 0x3C, 0xEC, 0x60, 0xC0}};
constexpr IID kIidIUnknown = {
    0x00000000, 0x0000, 0x0000, {0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46}};

constexpr PROPERTYKEY kPkeyDeviceFriendlyName = {
    {0xa45c254e, 0xdf1c, 0x4efd, {0x80, 0x20, 0x67, 0xd1, 0x46, 0xa8, 0x50, 0xe0}},
    14};

constexpr GUID kSubtypePcm = {
    0x00000001, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71}};
constexpr GUID kSubtypeIeeeFloat = {
    0x00000003, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71}};

constexpr uint64_t kClipCapMs = 60000;
constexpr size_t kMaxEndpointCount = 128;

uint64_t NowMs() {
  using namespace std::chrono;
  return static_cast<uint64_t>(
      duration_cast<milliseconds>(steady_clock::now().time_since_epoch())
          .count());
}

class ScopedComInit {
 public:
  explicit ScopedComInit(DWORD coinit = COINIT_MULTITHREADED) {
    HRESULT hr = ::CoInitializeEx(nullptr, coinit);
    if (hr == S_OK || hr == S_FALSE) {
      should_uninit_ = true;
      ok_ = true;
    } else if (hr == RPC_E_CHANGED_MODE) {
      // Thread already initialized COM in another apartment mode; usable.
      ok_ = true;
    }
  }
  ~ScopedComInit() {
    if (should_uninit_) {
      ::CoUninitialize();
    }
  }
  bool ok() const { return ok_; }

 private:
  bool should_uninit_ = false;
  bool ok_ = false;
};

void WriteLe16(uint8_t* dst, uint16_t v) {
  dst[0] = static_cast<uint8_t>(v & 0xFF);
  dst[1] = static_cast<uint8_t>((v >> 8) & 0xFF);
}

void WriteLe32(uint8_t* dst, uint32_t v) {
  dst[0] = static_cast<uint8_t>(v & 0xFF);
  dst[1] = static_cast<uint8_t>((v >> 8) & 0xFF);
  dst[2] = static_cast<uint8_t>((v >> 16) & 0xFF);
  dst[3] = static_cast<uint8_t>((v >> 24) & 0xFF);
}

int16_t FloatToPcm16(float sample) {
  if (!std::isfinite(sample)) return 0;
  float clamped = std::max(-1.0f, std::min(1.0f, sample));
  if (clamped < 0.0f) {
    int32_t v = static_cast<int32_t>(std::lrintf(clamped * 32768.0f));
    return static_cast<int16_t>(std::max<int32_t>(-32768, v));
  }
  int32_t v = static_cast<int32_t>(std::lrintf(clamped * 32767.0f));
  return static_cast<int16_t>(std::min<int32_t>(32767, v));
}

float ReadSampleNormalized(const uint8_t* ptr,
                           bool is_float,
                           uint16_t bits_per_sample) {
  if (is_float && bits_per_sample == 32) {
    float f = 0.0f;
    std::memcpy(&f, ptr, sizeof(float));
    return std::isfinite(f) ? std::max(-1.0f, std::min(1.0f, f)) : 0.0f;
  }
  if (!is_float && bits_per_sample == 16) {
    int16_t s = 0;
    std::memcpy(&s, ptr, sizeof(int16_t));
    return s < 0 ? static_cast<float>(s) / 32768.0f
                 : static_cast<float>(s) / 32767.0f;
  }
  if (!is_float && bits_per_sample == 24) {
    int32_t v = static_cast<int32_t>(ptr[0]) |
                (static_cast<int32_t>(ptr[1]) << 8) |
                (static_cast<int32_t>(static_cast<int8_t>(ptr[2])) << 16);
    return static_cast<float>(v) / 8388608.0f;
  }
  if (!is_float && bits_per_sample == 32) {
    int32_t s = 0;
    std::memcpy(&s, ptr, sizeof(int32_t));
    return static_cast<float>(static_cast<double>(s) / 2147483648.0);
  }
  return 0.0f;
}

void WriteSampleFromFloat(uint8_t* ptr,
                          float sample,
                          bool dst_float,
                          uint16_t dst_bits) {
  float clamped = std::isfinite(sample) ? std::max(-1.0f, std::min(1.0f, sample))
                                        : 0.0f;
  if (dst_float && dst_bits == 32) {
    std::memcpy(ptr, &clamped, sizeof(float));
  } else if (!dst_float && dst_bits == 16) {
    int16_t s = FloatToPcm16(clamped);
    std::memcpy(ptr, &s, sizeof(int16_t));
  } else if (!dst_float && dst_bits == 32) {
    int32_t s = static_cast<int32_t>(
        std::clamp(static_cast<double>(clamped) * 2147483647.0,
                   -2147483648.0, 2147483647.0));
    std::memcpy(ptr, &s, sizeof(int32_t));
  }
}

bool InspectWaveFormat(const WAVEFORMATEX* fmt,
                       uint32_t& rate_out,
                       uint16_t& channels_out,
                       bool& is_float_out,
                       uint16_t& bits_out) {
  if (fmt == nullptr || fmt->nSamplesPerSec == 0 || fmt->nChannels == 0) {
    return false;
  }
  rate_out = fmt->nSamplesPerSec;
  channels_out = fmt->nChannels;
  bits_out = fmt->wBitsPerSample;
  if (fmt->wFormatTag == WAVE_FORMAT_PCM) {
    is_float_out = false;
    return bits_out == 16 || bits_out == 24 || bits_out == 32;
  }
  if (fmt->wFormatTag == WAVE_FORMAT_IEEE_FLOAT) {
    is_float_out = true;
    return bits_out == 32;
  }
  if (fmt->wFormatTag == WAVE_FORMAT_EXTENSIBLE &&
      fmt->cbSize >= sizeof(WAVEFORMATEXTENSIBLE) - sizeof(WAVEFORMATEX)) {
    const auto* ext = reinterpret_cast<const WAVEFORMATEXTENSIBLE*>(fmt);
    if (std::memcmp(&ext->SubFormat, &kSubtypeIeeeFloat, sizeof(GUID)) == 0) {
      is_float_out = true;
      return bits_out == 32;
    }
    if (std::memcmp(&ext->SubFormat, &kSubtypePcm, sizeof(GUID)) == 0) {
      is_float_out = false;
      return bits_out == 16 || bits_out == 24 || bits_out == 32;
    }
  }
  return false;
}

class EndpointWatcher final : public IMMNotificationClient {
 public:
  explicit EndpointWatcher(KinaiyaWasapiAudioEngine* owner) : owner_(owner) {}

  void Detach() {
    std::lock_guard<std::mutex> lock(mu_);
    owner_ = nullptr;
  }

  ULONG STDMETHODCALLTYPE AddRef() override {
    return static_cast<ULONG>(ref_count_.fetch_add(1) + 1);
  }
  ULONG STDMETHODCALLTYPE Release() override {
    ULONG count = static_cast<ULONG>(ref_count_.fetch_sub(1) - 1);
    if (count == 0) delete this;
    return count;
  }
  HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid,
                                           void** ppv) override {
    if (ppv == nullptr) return E_POINTER;
    if (std::memcmp(&riid, &kIidIUnknown, sizeof(GUID)) == 0 ||
        std::memcmp(&riid, &kIidIMMNotificationClient, sizeof(GUID)) == 0) {
      *ppv = static_cast<IMMNotificationClient*>(this);
      AddRef();
      return S_OK;
    }
    *ppv = nullptr;
    return E_NOINTERFACE;
  }

  HRESULT STDMETHODCALLTYPE OnDeviceStateChanged(LPCWSTR device_id,
                                                 DWORD new_state) override {
    if (device_id != nullptr && new_state != DEVICE_STATE_ACTIVE) {
      NotifyRemoval(device_id);
    }
    return S_OK;
  }
  HRESULT STDMETHODCALLTYPE OnDeviceAdded(LPCWSTR) override { return S_OK; }
  HRESULT STDMETHODCALLTYPE OnDeviceRemoved(LPCWSTR device_id) override {
    if (device_id != nullptr) NotifyRemoval(device_id);
    return S_OK;
  }
  HRESULT STDMETHODCALLTYPE OnDefaultDeviceChanged(EDataFlow,
                                                   ERole,
                                                   LPCWSTR) override {
    return S_OK;
  }
  HRESULT STDMETHODCALLTYPE OnPropertyValueChanged(LPCWSTR,
                                                   const PROPERTYKEY) override {
    return S_OK;
  }

 private:
  void NotifyRemoval(LPCWSTR device_id) {
    std::string utf8_id;
    if (!win::WideToUtf8(device_id, utf8_id)) return;
    std::lock_guard<std::mutex> lock(mu_);
    if (owner_ != nullptr) {
      owner_->OnEndpointRemovedOrDisabled(utf8_id);
    }
  }

  std::atomic<LONG> ref_count_{1};
  std::mutex mu_;
  KinaiyaWasapiAudioEngine* owner_;
};

}  // namespace

std::string Base64Encode(const uint8_t* data, size_t size) {
  static constexpr char kTable[] =
      "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  std::string out;
  out.reserve(((size + 2) / 3) * 4);
  for (size_t i = 0; i < size; i += 3) {
    uint32_t b0 = data[i];
    uint32_t b1 = (i + 1 < size) ? data[i + 1] : 0;
    uint32_t b2 = (i + 2 < size) ? data[i + 2] : 0;
    uint32_t triple = (b0 << 16) | (b1 << 8) | b2;
    out.push_back(kTable[(triple >> 18) & 0x3F]);
    out.push_back(kTable[(triple >> 12) & 0x3F]);
    out.push_back((i + 1 < size) ? kTable[(triple >> 6) & 0x3F] : '=');
    out.push_back((i + 2 < size) ? kTable[triple & 0x3F] : '=');
  }
  return out;
}

bool Base64Decode(std::string_view encoded, std::vector<uint8_t>& out) {
  out.clear();
  if (encoded.size() % 4 != 0) return false;
  if (encoded.empty()) return true;

  auto val = [](char c) -> int {
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
  };

  size_t len = encoded.size();
  size_t padding = 0;
  if (encoded[len - 1] == '=') ++padding;
  if (encoded[len - 2] == '=') ++padding;
  out.reserve((len / 4) * 3 - padding);

  for (size_t i = 0; i < len; i += 4) {
    int v0 = val(encoded[i]);
    int v1 = val(encoded[i + 1]);
    if (v0 < 0 || v1 < 0) {
      out.clear();
      return false;
    }
    bool p2 = (encoded[i + 2] == '=');
    bool p3 = (encoded[i + 3] == '=');
    if ((p2 || p3) && i + 4 != len) {
      out.clear();
      return false;
    }
    if (p2 && !p3) {
      out.clear();
      return false;
    }
    int v2 = p2 ? 0 : val(encoded[i + 2]);
    int v3 = p3 ? 0 : val(encoded[i + 3]);
    if (v2 < 0 || v3 < 0) {
      out.clear();
      return false;
    }
    uint32_t triple = (static_cast<uint32_t>(v0) << 18) |
                      (static_cast<uint32_t>(v1) << 12) |
                      (static_cast<uint32_t>(v2) << 6) |
                      static_cast<uint32_t>(v3);
    out.push_back(static_cast<uint8_t>((triple >> 16) & 0xFF));
    if (!p2) out.push_back(static_cast<uint8_t>((triple >> 8) & 0xFF));
    if (!p3) out.push_back(static_cast<uint8_t>(triple & 0xFF));
  }
  return true;
}

bool BuildMono16kPcm16Wav(const std::vector<int16_t>& samples,
                          std::vector<uint8_t>& wav_out) {
  wav_out.clear();
  if (samples.empty() || samples.size() > kMaxClipSamples) {
    return false;
  }
  const uint32_t data_bytes = static_cast<uint32_t>(samples.size() * 2);
  wav_out.resize(44 + data_bytes);
  uint8_t* h = wav_out.data();
  std::memcpy(h + 0, "RIFF", 4);
  WriteLe32(h + 4, 36u + data_bytes);
  std::memcpy(h + 8, "WAVE", 4);
  std::memcpy(h + 12, "fmt ", 4);
  WriteLe32(h + 16, 16u);                  // PCM fmt chunk size
  WriteLe16(h + 20, 1u);                   // PCM format tag
  WriteLe16(h + 22, 1u);                   // Mono
  WriteLe32(h + 24, kCaptureSampleRate);   // 16000 Hz
  WriteLe32(h + 28, kCaptureSampleRate * 2u);
  WriteLe16(h + 32, 2u);                   // Block align
  WriteLe16(h + 34, 16u);                  // Bits per sample
  std::memcpy(h + 36, "data", 4);
  WriteLe32(h + 40, data_bytes);

  for (size_t i = 0; i < samples.size(); ++i) {
    WriteLe16(h + 44 + i * 2, static_cast<uint16_t>(samples[i]));
  }
  return true;
}

bool ResampleInterleavedToMono16k(const uint8_t* data,
                                  size_t frame_count,
                                  uint32_t src_rate,
                                  uint16_t src_channels,
                                  bool is_float,
                                  uint16_t bits_per_sample,
                                  std::vector<int16_t>& out) {
  out.clear();
  if (data == nullptr || frame_count == 0 || src_rate == 0 ||
      src_channels == 0) {
    return false;
  }
  if (is_float && bits_per_sample != 32) return false;
  if (!is_float && bits_per_sample != 16 && bits_per_sample != 24 &&
      bits_per_sample != 32) {
    return false;
  }

  const size_t bytes_per_sample = bits_per_sample / 8;
  const size_t frame_stride = bytes_per_sample * src_channels;

  std::vector<float> mono(frame_count, 0.0f);
  for (size_t f = 0; f < frame_count; ++f) {
    double sum = 0.0;
    const uint8_t* frame_ptr = data + f * frame_stride;
    for (uint16_t c = 0; c < src_channels; ++c) {
      sum += ReadSampleNormalized(frame_ptr + c * bytes_per_sample, is_float,
                                  bits_per_sample);
    }
    mono[f] = static_cast<float>(sum / static_cast<double>(src_channels));
  }

  if (src_rate == kCaptureSampleRate) {
    out.resize(frame_count);
    for (size_t i = 0; i < frame_count; ++i) {
      out[i] = FloatToPcm16(mono[i]);
    }
    return true;
  }

  const double ratio =
      static_cast<double>(kCaptureSampleRate) / static_cast<double>(src_rate);
  const size_t out_frames = std::max<size_t>(
      1, static_cast<size_t>(std::floor(static_cast<double>(frame_count) * ratio)));
  out.resize(out_frames);
  const double step =
      static_cast<double>(src_rate) / static_cast<double>(kCaptureSampleRate);
  for (size_t i = 0; i < out_frames; ++i) {
    double pos = static_cast<double>(i) * step;
    size_t idx0 = static_cast<size_t>(pos);
    if (idx0 >= frame_count) idx0 = frame_count - 1;
    size_t idx1 = (idx0 + 1 < frame_count) ? idx0 + 1 : idx0;
    double frac = pos - static_cast<double>(idx0);
    float interpolated = static_cast<float>(
        mono[idx0] * (1.0 - frac) + mono[idx1] * frac);
    out[i] = FloatToPcm16(interpolated);
  }
  return true;
}

bool ResampleMono16ToRenderFormat(const int16_t* src,
                                  size_t src_frames,
                                  uint32_t src_rate,
                                  uint32_t dst_rate,
                                  uint16_t dst_channels,
                                  bool dst_float,
                                  uint16_t dst_bits,
                                  std::vector<uint8_t>& dst_out) {
  dst_out.clear();
  if (src == nullptr || src_frames == 0 || src_rate == 0 || dst_rate == 0 ||
      dst_channels == 0) {
    return false;
  }
  if (dst_float && dst_bits != 32) return false;
  if (!dst_float && dst_bits != 16 && dst_bits != 32) return false;

  const size_t out_frames =
      (src_rate == dst_rate)
          ? src_frames
          : std::max<size_t>(
                1, static_cast<size_t>(std::llround(
                       static_cast<double>(src_frames) *
                       static_cast<double>(dst_rate) /
                       static_cast<double>(src_rate))));

  const size_t bytes_per_sample = dst_bits / 8;
  dst_out.resize(out_frames * dst_channels * bytes_per_sample);

  const double step =
      static_cast<double>(src_rate) / static_cast<double>(dst_rate);
  for (size_t i = 0; i < out_frames; ++i) {
    float sample = 0.0f;
    if (src_rate == dst_rate) {
      int16_t s = src[i];
      sample = s < 0 ? static_cast<float>(s) / 32768.0f
                     : static_cast<float>(s) / 32767.0f;
    } else {
      double pos = static_cast<double>(i) * step;
      size_t idx0 = static_cast<size_t>(pos);
      if (idx0 >= src_frames) idx0 = src_frames - 1;
      size_t idx1 = (idx0 + 1 < src_frames) ? idx0 + 1 : idx0;
      double frac = pos - static_cast<double>(idx0);
      auto norm = [](int16_t s) {
        return s < 0 ? static_cast<float>(s) / 32768.0f
                     : static_cast<float>(s) / 32767.0f;
      };
      sample = static_cast<float>(norm(src[idx0]) * (1.0 - frac) +
                                  norm(src[idx1]) * frac);
    }
    uint8_t* frame_ptr = dst_out.data() + i * dst_channels * bytes_per_sample;
    for (uint16_t c = 0; c < dst_channels; ++c) {
      WriteSampleFromFloat(frame_ptr + c * bytes_per_sample, sample, dst_float,
                           dst_bits);
    }
  }
  return true;
}

bool VadConfig::IsValid() const {
  return (sensitivity == "low" || sensitivity == "balanced" ||
          sensitivity == "high") &&
         min_speech_ms >= 100 && min_speech_ms <= 2000 &&
         barge_ms >= 100 && barge_ms <= 2000 &&
         end_silence_ms >= 400 && end_silence_ms <= 5000;
}

// ---- IncrementalPcmFifo ----

void IncrementalPcmFifo::Reset(int64_t new_epoch) {
  epoch_ = new_epoch;
  buffer_.clear();
  received_samples_ = 0;
  sample_offset_ = 0;
  next_sequence_ = 1;
  fault_.reset();
  pending_.reset();
  acknowledged_.reset();
  last_rotation_.reset();
}

void IncrementalPcmFifo::Clear() {
  epoch_.reset();
  buffer_.clear();
  received_samples_ = 0;
  sample_offset_ = 0;
  next_sequence_ = 1;
  fault_.reset();
  pending_.reset();
  acknowledged_.reset();
  last_rotation_.reset();
}

bool IncrementalPcmFifo::HasSession() const { return epoch_.has_value(); }

std::optional<int64_t> IncrementalPcmFifo::Epoch() const { return epoch_; }

void IncrementalPcmFifo::PushSamples(const int16_t* samples, size_t count) {
  if (!epoch_.has_value() || fault_.has_value() || samples == nullptr ||
      count == 0) {
    return;
  }
  if (received_samples_ + static_cast<int64_t>(count) >
      static_cast<int64_t>(kMaxIncrementalSamples)) {
    fault_ = "stream_limit";
    return;
  }
  buffer_.insert(buffer_.end(), samples, samples + count);
  received_samples_ += static_cast<int64_t>(count);
}

void IncrementalPcmFifo::SetFault(const std::string& fault_code) {
  if (epoch_.has_value() && !fault_.has_value()) {
    fault_ = fault_code;
  }
}

IncrementalPcmStateSnapshot IncrementalPcmFifo::State(
    bool active,
    bool cleanup_pending) const {
  IncrementalPcmStateSnapshot s;
  s.capture_epoch = epoch_;
  s.sample_rate = kCaptureSampleRate;
  s.buffered_samples = static_cast<int64_t>(buffer_.size());
  s.received_samples = received_samples_;
  s.sample_offset = sample_offset_;
  s.next_sequence = next_sequence_;
  s.active = epoch_.has_value() && !fault_.has_value() && active;
  s.fault = fault_;
  s.cleanup_pending = cleanup_pending;
  s.max_stream_samples = kMaxIncrementalSamples;
  s.max_chunk_samples = kMaxIncrementalChunkSamples;
  return s;
}

std::optional<IncrementalPcmPacketData> IncrementalPcmFifo::Peek(
    bool user_speaking) {
  if (!epoch_.has_value()) return std::nullopt;
  if (pending_.has_value()) return pending_;
  if (buffer_.empty()) return std::nullopt;
  if (next_sequence_ > static_cast<int64_t>(kMaxIncrementalSequence)) {
    SetFault("sequence_limit");
    return std::nullopt;
  }
  const size_t count =
      std::min(buffer_.size(), static_cast<size_t>(kMaxIncrementalChunkSamples));
  IncrementalPcmPacketData pkt;
  pkt.capture_epoch = *epoch_;
  pkt.sequence = next_sequence_;
  pkt.sample_offset = sample_offset_;
  pkt.sample_count = static_cast<int64_t>(count);
  pkt.sample_rate = kCaptureSampleRate;
  pkt.user_speaking = user_speaking;
  std::vector<uint8_t> le_bytes(count * 2);
  for (size_t i = 0; i < count; ++i) {
    WriteLe16(le_bytes.data() + i * 2, static_cast<uint16_t>(buffer_[i]));
  }
  pkt.pcm16_base64 = Base64Encode(le_bytes.data(), le_bytes.size());
  pending_ = pkt;
  return pending_;
}

bool IncrementalPcmFifo::Acknowledge(int64_t epoch,
                                     int64_t sequence,
                                     int64_t sample_offset,
                                     int64_t sample_count) {
  if (!epoch_.has_value() || *epoch_ != epoch) {
    return false;
  }
  if (acknowledged_.has_value() &&
      acknowledged_->capture_epoch == epoch &&
      acknowledged_->sequence == sequence &&
      acknowledged_->sample_offset == sample_offset &&
      acknowledged_->sample_count == sample_count) {
    return true;
  }
  if (!pending_.has_value() || pending_->capture_epoch != epoch ||
      pending_->sequence != sequence ||
      pending_->sample_offset != sample_offset ||
      pending_->sample_count != sample_count ||
      sample_count < 1 ||
      sample_count > static_cast<int64_t>(kMaxIncrementalChunkSamples) ||
      static_cast<size_t>(sample_count) > buffer_.size()) {
    return false;
  }
  buffer_.erase(buffer_.begin(),
                buffer_.begin() + static_cast<ptrdiff_t>(sample_count));
  sample_offset_ += sample_count;
  next_sequence_ += 1;
  acknowledged_ = IncrementalPcmIdentityData{epoch, sequence, sample_offset,
                                             sample_count};
  pending_.reset();
  return true;
}

std::optional<IncrementalPcmRotationData>
IncrementalPcmFifo::MatchingLastRotation(
    const IncrementalPcmBoundaryData& expected) const {
  if (!last_rotation_.has_value() || !epoch_.has_value()) {
    return std::nullopt;
  }
  if (last_rotation_->capture_epoch == *epoch_ &&
      last_rotation_->original.capture_epoch == expected.capture_epoch &&
      last_rotation_->original.next_sequence == expected.next_sequence &&
      last_rotation_->original.sample_offset == expected.sample_offset) {
    return last_rotation_;
  }
  return std::nullopt;
}

std::optional<IncrementalPcmRotationData> IncrementalPcmFifo::Rotate(
    const IncrementalPcmBoundaryData& expected,
    int64_t new_epoch) {
  if (auto replay = MatchingLastRotation(expected); replay.has_value()) {
    return replay;
  }
  if (!epoch_.has_value() || fault_.has_value() || pending_.has_value() ||
      *epoch_ != expected.capture_epoch ||
      next_sequence_ != expected.next_sequence ||
      sample_offset_ != expected.sample_offset || new_epoch <= *epoch_) {
    return std::nullopt;
  }
  IncrementalPcmRotationData rot;
  rot.original = expected;
  rot.capture_epoch = new_epoch;

  epoch_ = new_epoch;
  next_sequence_ = 1;
  sample_offset_ = 0;
  received_samples_ = static_cast<int64_t>(buffer_.size());
  pending_.reset();
  acknowledged_.reset();
  last_rotation_ = rot;
  return rot;
}

// ---- AdaptiveVadTracker ----

void AdaptiveVadTracker::Configure(const VadConfig& cfg) {
  if (!cfg.IsValid()) return;
  bool adaptive_changed = (cfg.adaptive != config_.adaptive);
  config_ = cfg;
  if (adaptive_changed) {
    QueueNoiseCalibration();
  }
  voice_since_ms_ = 0;
  barge_since_ms_ = 0;
}

void AdaptiveVadTracker::QueueNoiseCalibration() {
  calibration_pending_ = true;
  calibrating_until_ms_ = 0;
  last_idle_recal_ms_ = 0;
  noise_samples_.clear();
  idle_noise_samples_.clear();
}

void AdaptiveVadTracker::ResetActivity(int64_t epoch, uint64_t now_ms) {
  epoch_ = epoch;
  speaking_ = false;
  voice_since_ms_ = 0;
  last_voice_ms_ = 0;
  barge_since_ms_ = 0;
  barged_ = false;
  clip_start_ms_ = now_ms;
  cap_fired_ = false;
}

void AdaptiveVadTracker::UpdateNoise(double level,
                                     uint64_t now_ms,
                                     bool playback_active) {
  if (!config_.adaptive) return;
  auto percentile = [](std::vector<double> samples) -> double {
    if (samples.empty()) return 0.015;
    std::sort(samples.begin(), samples.end());
    size_t idx = static_cast<size_t>(samples.size() * 0.60);
    if (idx >= samples.size()) idx = samples.size() - 1;
    return std::max(0.002, std::min(0.035, samples[idx]));
  };

  bool idle = !speaking_ && !playback_active;
  double quiet_thresh = std::max(noise_ * 2.2 + 0.006, noise_ * 2.0 + 0.008);
  bool quiet = level < quiet_thresh;
  if (!idle ||
      (!quiet && !calibration_pending_ && calibrating_until_ms_ == 0)) {
    idle_noise_samples_.clear();
    if (calibrating_until_ms_ != 0) QueueNoiseCalibration();
    return;
  }
  if (calibration_pending_) {
    calibration_pending_ = false;
    calibrating_until_ms_ = now_ms + 900;
    last_idle_recal_ms_ = now_ms;
  }
  if (calibrating_until_ms_ != 0 && now_ms < calibrating_until_ms_) {
    noise_samples_.push_back(level);
    if (noise_samples_.size() > 240) noise_samples_.erase(noise_samples_.begin());
    noise_ = percentile(noise_samples_);
    return;
  }
  calibrating_until_ms_ = 0;
  noise_samples_.clear();
  idle_noise_samples_.push_back(level);
  if (idle_noise_samples_.size() > 240) {
    idle_noise_samples_.erase(idle_noise_samples_.begin());
  }
  if (now_ms - last_idle_recal_ms_ >= 10000 &&
      idle_noise_samples_.size() >= 30) {
    double p = percentile(idle_noise_samples_);
    noise_ = std::max(0.002, std::min(0.035, noise_ * 0.70 + p * 0.30));
    idle_noise_samples_.clear();
    last_idle_recal_ms_ = now_ms;
  }
}

AdaptiveVadTracker::SampleOutput AdaptiveVadTracker::ProcessRms(
    double rms,
    uint64_t now_ms,
    bool playback_active,
    bool stream_or_window_mode) {
  SampleOutput res;
  double r = std::isfinite(rms) ? std::max(0.0, std::min(1.0, rms)) : 0.0;
  UpdateNoise(r, now_ms, playback_active);

  double factor = 1.0;
  if (config_.sensitivity == "high") factor = 0.75;
  else if (config_.sensitivity == "low") factor = 1.25;

  double silence =
      (config_.adaptive
           ? std::max(0.012, std::min(0.045, noise_ * 2.2 + 0.006))
           : 0.022) *
      factor;
  double speech =
      (config_.adaptive
           ? std::max(0.026,
                      std::min(0.085,
                               std::max(silence / factor + 0.010,
                                        noise_ * 3.4 + 0.012)))
           : 0.035) *
      factor;

  bool voice = r > speech || (speaking_ && r >= silence);
  if (stream_or_window_mode) {
    speaking_ = voice;
    res.speaking = voice;
    return res;
  }

  if (playback_active && !barged_) {
    if (r > speech) {
      if (barge_since_ms_ == 0) barge_since_ms_ = now_ms;
      if (now_ms - barge_since_ms_ >= static_cast<uint64_t>(config_.barge_ms)) {
        barged_ = true;
        res.barge_fired = true;
      }
    } else if (r < silence) {
      barge_since_ms_ = 0;
    }
  }

  if (voice) {
    last_voice_ms_ = now_ms;
    if (!speaking_) {
      if (voice_since_ms_ == 0) voice_since_ms_ = now_ms;
      if (now_ms - voice_since_ms_ >=
          static_cast<uint64_t>(config_.min_speech_ms)) {
        speaking_ = true;
        res.start_fired = true;
      }
    }
  } else {
    if (!speaking_) voice_since_ms_ = 0;
    if (speaking_ &&
        now_ms - last_voice_ms_ >=
            static_cast<uint64_t>(config_.end_silence_ms)) {
      speaking_ = false;
      voice_since_ms_ = 0;
      barge_since_ms_ = 0;
      barged_ = false;
      res.end_fired = true;
    }
  }

  if (!cap_fired_ && clip_start_ms_ != 0 &&
      now_ms - clip_start_ms_ >= kClipCapMs) {
    cap_fired_ = true;
    res.clip_cap_fired = true;
  }
  res.speaking = speaking_;
  return res;
}

// ---- PlaybackDrainTracker ----

uint64_t PlaybackDrainTracker::StartNewGeneration() {
  ++generation_;
  active_ = false;
  pending_chunks_ = 0;
  frames_queued_ = 0;
  frames_written_ = 0;
  baseline_clock_frames_ = 0;
  has_clock_baseline_ = false;
  zero_padding_polls_ = 0;
  return generation_;
}

void PlaybackDrainTracker::OnChunkEnqueued() {
  ++pending_chunks_;
  active_ = true;
  zero_padding_polls_ = 0;
}

void PlaybackDrainTracker::OnChunkConverted(uint64_t device_frames) {
  if (pending_chunks_ > 0) --pending_chunks_;
  if (device_frames > 0) {
    frames_queued_ += device_frames;
    active_ = true;
    zero_padding_polls_ = 0;
  }
}

void PlaybackDrainTracker::OnFramesQueued(uint64_t device_frames) {
  if (device_frames == 0) return;
  frames_queued_ += device_frames;
  active_ = true;
  zero_padding_polls_ = 0;
}

void PlaybackDrainTracker::SyncClockBaseline(uint64_t clock_frames_played,
                                             bool clock_supported) {
  if (clock_supported && !has_clock_baseline_) {
    baseline_clock_frames_ = clock_frames_played;
    has_clock_baseline_ = true;
  }
}

void PlaybackDrainTracker::OnFramesWrittenToRenderBuffer(uint64_t device_frames) {
  frames_written_ += device_frames;
  if (device_frames > 0) {
    zero_padding_polls_ = 0;
  }
}

DrainTransition PlaybackDrainTracker::EvaluateDrain(uint32_t current_padding,
                                                    uint64_t clock_frames_played,
                                                    bool clock_supported) {
  if (!active_) return DrainTransition::kIdle;
  if (clock_supported && !has_clock_baseline_) {
    baseline_clock_frames_ = clock_frames_played;
    has_clock_baseline_ = true;
  }
  // Still have unconverted chunks or un-submitted PCM frames queued.
  if (pending_chunks_ > 0 || frames_written_ < frames_queued_) {
    zero_padding_polls_ = 0;
    return DrainTransition::kPlaying;
  }
  // Hardware buffer still holds unplayed audio frames.
  if (current_padding > 0) {
    zero_padding_polls_ = 0;
    return DrainTransition::kPlaying;
  }
  // Verify IAudioClock has played through all written frames when supported.
  if (clock_supported) {
    uint64_t elapsed = (clock_frames_played >= baseline_clock_frames_)
                           ? (clock_frames_played - baseline_clock_frames_)
                           : 0;
    if (elapsed >= frames_written_) {
      active_ = false;
      return DrainTransition::kDrained;
    }
    ++zero_padding_polls_;
    // Guard against hardware clock quantization lag after padding hits 0.
    if (zero_padding_polls_ >= 3) {
      active_ = false;
      return DrainTransition::kDrained;
    }
    return DrainTransition::kPlaying;
  }

  ++zero_padding_polls_;
  if (zero_padding_polls_ >= 2) {
    active_ = false;
    return DrainTransition::kDrained;
  }
  return DrainTransition::kPlaying;
}

DrainTransition PlaybackDrainTracker::MarkStopped() {
  ++generation_;
  bool was_active = active_;
  active_ = false;
  pending_chunks_ = 0;
  frames_queued_ = 0;
  frames_written_ = 0;
  baseline_clock_frames_ = 0;
  has_clock_baseline_ = false;
  zero_padding_polls_ = 0;
  return was_active ? DrainTransition::kStopped : DrainTransition::kIdle;
}

// ---- KinaiyaWasapiAudioEngine ----

struct KinaiyaWasapiAudioEngine::Impl {
  std::mutex mu;
  std::condition_variable cv;

  // Device selection state (IDs are never persisted or guessed on failure).
  std::string selected_input_id;
  std::string selected_output_id;
  bool output_failed = false;

  // Capture state.
  bool armed = false;
  bool recording_oneshot = false;
  bool clip_recording = false;
  bool native_pcm_enabled = false;
  bool incremental_pcm_enabled = false;
  bool cleanup_pending = false;
  bool clip_overflowed = false;
  int64_t capture_epoch = 0;
  std::vector<int16_t> clip_samples;
  IncrementalPcmFifo incremental_fifo;
  AdaptiveVadTracker vad;
  std::vector<std::function<void(const IncrementalPcmStateSnapshot&)>>
      incremental_waiters;

  HANDLE capture_stop_event = nullptr;
  std::thread capture_thread;
  std::atomic<bool> capture_running{false};

  // Playback state.
  struct QueuedPcmChunk {
    std::vector<int16_t> samples;
    uint32_t sample_rate = 24000;
  };
  std::deque<QueuedPcmChunk> playback_queue;
  PlaybackDrainTracker drain;
  double current_playback_rms = 0.0;
  std::vector<std::function<void(const std::string&)>> playback_waiters;

  HANDLE playback_stop_event = nullptr;
  HANDLE playback_wake_event = nullptr;
  std::thread playback_thread;
  std::atomic<bool> playback_thread_running{false};
  std::atomic<bool> playback_restart_requested{false};

  // Events queue for pollBridgeEvents().
  std::vector<BridgeEvent> events;

  // Topology watcher runs on a dedicated thread so CoInitializeEx stays alive
  // for the entire lifetime of IMMDeviceEnumerator and EndpointWatcher.
  HANDLE watcher_stop_event = nullptr;
  std::thread watcher_thread;
  bool disposed = false;

  void PushEventLocked(BridgeEvent ev) {
    if (events.size() >= 256) {
      events.erase(events.begin());
    }
    events.push_back(std::move(ev));
  }

  void NotifyIncrementalWaitersLocked(std::unique_lock<std::mutex>& lock) {
    auto waiters = std::move(incremental_waiters);
    incremental_waiters.clear();
    IncrementalPcmStateSnapshot snap =
        incremental_fifo.State(armed && capture_running.load(), cleanup_pending);
    if (waiters.empty()) return;
    lock.unlock();
    for (auto& cb : waiters) {
      if (cb) cb(snap);
    }
    lock.lock();
  }

  void ResolvePlaybackWaitersLocked(std::unique_lock<std::mutex>& lock,
                                    const std::string& status) {
    auto waiters = std::move(playback_waiters);
    playback_waiters.clear();
    if (waiters.empty()) return;
    lock.unlock();
    for (auto& cb : waiters) {
      if (cb) cb(status);
    }
    lock.lock();
  }
};

namespace {

bool EnumerateEndpoints(EDataFlow flow,
                        const std::string& selected_id,
                        std::vector<AudioEndpointInfo>& out) {
  out.clear();
  ScopedComInit com(COINIT_MULTITHREADED);
  if (!com.ok()) return false;

  IMMDeviceEnumerator* enumerator = nullptr;
  HRESULT hr = ::CoCreateInstance(
      kClsidMMDeviceEnumerator, nullptr, CLSCTX_ALL, kIidIMMDeviceEnumerator,
      reinterpret_cast<void**>(&enumerator));
  if (FAILED(hr) || enumerator == nullptr) return false;

  IMMDeviceCollection* collection = nullptr;
  hr = enumerator->EnumAudioEndpoints(flow, DEVICE_STATE_ACTIVE, &collection);
  if (FAILED(hr) || collection == nullptr) {
    enumerator->Release();
    return false;
  }

  UINT count = 0;
  hr = collection->GetCount(&count);
  if (SUCCEEDED(hr)) {
    const UINT capped = std::min<UINT>(count, static_cast<UINT>(kMaxEndpointCount));
    for (UINT i = 0; i < capped; ++i) {
      IMMDevice* device = nullptr;
      if (FAILED(collection->Item(i, &device)) || device == nullptr) continue;

      LPWSTR wide_id = nullptr;
      std::string id;
      if (SUCCEEDED(device->GetId(&wide_id)) && wide_id != nullptr) {
        win::WideToUtf8(wide_id, id);
        ::CoTaskMemFree(wide_id);
      }

      std::string label = "Audio device";
      IPropertyStore* props = nullptr;
      if (SUCCEEDED(device->OpenPropertyStore(STGM_READ, &props)) &&
          props != nullptr) {
        PROPVARIANT pv;
        ::PropVariantInit(&pv);
        if (SUCCEEDED(props->GetValue(kPkeyDeviceFriendlyName, &pv))) {
          if (pv.vt == VT_LPWSTR && pv.pwszVal != nullptr) {
            std::string utf8_label;
            if (win::WideToUtf8(pv.pwszVal, utf8_label) &&
                !utf8_label.empty()) {
              label = std::move(utf8_label);
            }
          }
          ::PropVariantClear(&pv);
        }
        props->Release();
      }
      device->Release();

      if (!id.empty() && id.size() <= 4096) {
        AudioEndpointInfo info;
        info.id = std::move(id);
        info.label = std::move(label);
        info.selected = (!selected_id.empty() && info.id == selected_id);
        out.push_back(std::move(info));
      }
    }
  }

  collection->Release();
  enumerator->Release();
  return SUCCEEDED(hr);
}

bool EndpointExistsAndActive(EDataFlow flow, const std::string& opaque_id) {
  std::vector<AudioEndpointInfo> list;
  if (!EnumerateEndpoints(flow, opaque_id, list)) return false;
  for (const auto& item : list) {
    if (item.id == opaque_id) return true;
  }
  return false;
}

}  // namespace

KinaiyaWasapiAudioEngine::KinaiyaWasapiAudioEngine()
    : impl_(std::make_unique<Impl>()) {
  impl_->capture_stop_event = ::CreateEventW(nullptr, TRUE, FALSE, nullptr);
  impl_->playback_stop_event = ::CreateEventW(nullptr, TRUE, FALSE, nullptr);
  impl_->playback_wake_event = ::CreateEventW(nullptr, FALSE, FALSE, nullptr);
  impl_->watcher_stop_event = ::CreateEventW(nullptr, TRUE, FALSE, nullptr);

  if (impl_->watcher_stop_event != nullptr) {
    HANDLE stop_event = impl_->watcher_stop_event;
    impl_->watcher_thread = std::thread([this, stop_event]() {
      if (::WaitForSingleObject(stop_event, 0) == WAIT_OBJECT_0) return;
      ScopedComInit com(COINIT_MULTITHREADED);
      if (!com.ok()) return;
      IMMDeviceEnumerator* enumerator = nullptr;
      if (FAILED(::CoCreateInstance(kClsidMMDeviceEnumerator, nullptr,
                                    CLSCTX_ALL, kIidIMMDeviceEnumerator,
                                    reinterpret_cast<void**>(&enumerator))) ||
          enumerator == nullptr) {
        return;
      }
      auto* watcher = new EndpointWatcher(this);
      if (SUCCEEDED(enumerator->RegisterEndpointNotificationCallback(watcher))) {
        ::WaitForSingleObject(stop_event, INFINITE);
        watcher->Detach();
        enumerator->UnregisterEndpointNotificationCallback(watcher);
      } else {
        watcher->Detach();
      }
      watcher->Release();
      enumerator->Release();
    });
  }
}

KinaiyaWasapiAudioEngine::~KinaiyaWasapiAudioEngine() {
  Dispose();
  if (impl_->watcher_stop_event != nullptr) {
    ::SetEvent(impl_->watcher_stop_event);
  }
  if (impl_->watcher_thread.joinable()) {
    impl_->watcher_thread.join();
  }
  if (impl_->watcher_stop_event != nullptr) {
    ::CloseHandle(impl_->watcher_stop_event);
  }
  if (impl_->capture_stop_event != nullptr) {
    ::CloseHandle(impl_->capture_stop_event);
  }
  if (impl_->playback_stop_event != nullptr) {
    ::CloseHandle(impl_->playback_stop_event);
  }
  if (impl_->playback_wake_event != nullptr) {
    ::CloseHandle(impl_->playback_wake_event);
  }
}

bool KinaiyaWasapiAudioEngine::AvailableMic() {
  std::vector<AudioEndpointInfo> inputs;
  return EnumerateEndpoints(eCapture, "", inputs) && !inputs.empty();
}

bool KinaiyaWasapiAudioEngine::AvailablePlayback() {
  std::vector<AudioEndpointInfo> outputs;
  return EnumerateEndpoints(eRender, "", outputs) && !outputs.empty();
}

bool KinaiyaWasapiAudioEngine::ListAudioInputs(
    std::vector<AudioEndpointInfo>& out) {
  std::string selected;
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    selected = impl_->selected_input_id;
  }
  return EnumerateEndpoints(eCapture, selected, out);
}

std::string KinaiyaWasapiAudioEngine::SelectAudioInput(
    const std::string& opaque_id) {
  if (opaque_id.empty() || opaque_id.size() > 4096) return "invalid";
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    if (impl_->armed || impl_->recording_oneshot || impl_->cleanup_pending) {
      return "busy";
    }
  }
  if (!EndpointExistsAndActive(eCapture, opaque_id)) {
    return "unavailable";
  }
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (impl_->armed || impl_->recording_oneshot || impl_->cleanup_pending) {
    return "busy";
  }
  impl_->selected_input_id = opaque_id;
  return "selected";
}

std::string KinaiyaWasapiAudioEngine::UseDefaultAudioInput() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (impl_->armed || impl_->recording_oneshot || impl_->cleanup_pending) {
    return "busy";
  }
  impl_->selected_input_id.clear();
  return "default";
}

bool KinaiyaWasapiAudioEngine::ListAudioOutputs(
    std::vector<AudioEndpointInfo>& out) {
  std::string selected;
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    if (impl_->output_failed) return false;
    selected = impl_->selected_output_id;
  }
  return EnumerateEndpoints(eRender, selected, out);
}

std::string KinaiyaWasapiAudioEngine::SelectAudioOutput(
    const std::string& opaque_id) {
  if (opaque_id.empty() || opaque_id.size() > 4096) return "invalid";
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    if (impl_->drain.IsActive() || !impl_->playback_queue.empty()) {
      return "busy";
    }
  }
  if (!EndpointExistsAndActive(eRender, opaque_id)) {
    return "unavailable";
  }
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (impl_->drain.IsActive() || !impl_->playback_queue.empty()) {
    return "busy";
  }
  impl_->selected_output_id = opaque_id;
  impl_->output_failed = false;
  impl_->playback_restart_requested.store(true);
  if (impl_->playback_wake_event != nullptr) {
    ::SetEvent(impl_->playback_wake_event);
  }
  return "selected";
}

std::string KinaiyaWasapiAudioEngine::UseDefaultAudioOutput() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (impl_->drain.IsActive() || !impl_->playback_queue.empty()) {
    return "busy";
  }
  impl_->selected_output_id.clear();
  impl_->output_failed = false;
  impl_->playback_restart_requested.store(true);
  if (impl_->playback_wake_event != nullptr) {
    ::SetEvent(impl_->playback_wake_event);
  }
  return "default";
}

void KinaiyaWasapiAudioEngine::OnEndpointRemovedOrDisabled(
    const std::string& endpoint_id) {
  bool stop_cap = false;
  bool stop_play = false;
  {
    std::unique_lock<std::mutex> lock(impl_->mu);
    if (impl_->disposed) return;
    if (!impl_->selected_input_id.empty() &&
        impl_->selected_input_id == endpoint_id) {
      if (impl_->armed || impl_->recording_oneshot) {
        stop_cap = true;
        impl_->PushEventLocked(
            {"native-input-unavailable", impl_->capture_epoch, std::nullopt,
             std::nullopt, std::nullopt});
        impl_->incremental_fifo.SetFault("capture_unavailable");
        impl_->NotifyIncrementalWaitersLocked(lock);
      }
    }
    if (!impl_->selected_output_id.empty() &&
        impl_->selected_output_id == endpoint_id) {
      impl_->output_failed = true;
      stop_play = true;
      impl_->PushEventLocked(
          {"audio_output", std::nullopt, std::nullopt, "unavailable",
           std::nullopt});
    }
  }
  if (stop_play) {
    StopPlayback();
  }
  if (stop_cap && impl_->capture_stop_event != nullptr) {
    ::SetEvent(impl_->capture_stop_event);
  }
}

std::string KinaiyaWasapiAudioEngine::StartArmed() {
  StopPlayback();
  std::string target_input_id;
  bool is_incremental = false;
  int64_t new_epoch = 0;
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    if (impl_->disposed) return "unavailable";
    if (impl_->armed) return "armed";
    if (impl_->incremental_pcm_enabled && impl_->incremental_fifo.HasSession()) {
      return "unavailable";
    }
    target_input_id = impl_->selected_input_id;
    is_incremental = impl_->incremental_pcm_enabled;
    new_epoch = impl_->capture_epoch + 1;
  }

  // Verify explicit device exists before arming (never silently fall back).
  if (!target_input_id.empty() &&
      !EndpointExistsAndActive(eCapture, target_input_id)) {
    return "unavailable";
  }

  if (impl_->capture_thread.joinable()) {
    if (impl_->capture_stop_event != nullptr) {
      ::SetEvent(impl_->capture_stop_event);
    }
    impl_->capture_thread.join();
  }

  HANDLE ready_event = ::CreateEventW(nullptr, TRUE, FALSE, nullptr);
  if (ready_event == nullptr) return "unavailable";
  auto init_ok = std::make_shared<std::atomic<bool>>(false);

  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    impl_->armed = true;
    impl_->recording_oneshot = false;
    impl_->clip_recording = false;
    impl_->clip_overflowed = false;
    impl_->clip_samples.clear();
    impl_->capture_epoch = new_epoch;
    impl_->vad.QueueNoiseCalibration();
    impl_->vad.ResetActivity(new_epoch, NowMs());
    if (is_incremental) {
      impl_->incremental_fifo.Reset(new_epoch);
    }
    if (impl_->capture_stop_event != nullptr) {
      ::ResetEvent(impl_->capture_stop_event);
    }
    impl_->capture_running.store(true);
  }

  impl_->capture_thread = std::thread([this, target_input_id, ready_event,
                                       init_ok]() {
    ScopedComInit com(COINIT_MULTITHREADED);
    IMMDeviceEnumerator* enumerator = nullptr;
    IMMDevice* device = nullptr;
    IAudioClient* client = nullptr;
    IAudioCaptureClient* capture = nullptr;
    WAVEFORMATEX* mix_fmt = nullptr;
    HANDLE sample_event = ::CreateEventW(nullptr, FALSE, FALSE, nullptr);

    auto cleanup_com = [&]() {
      if (capture != nullptr) capture->Release();
      if (client != nullptr) {
        client->Stop();
        client->Release();
      }
      if (mix_fmt != nullptr) ::CoTaskMemFree(mix_fmt);
      if (device != nullptr) device->Release();
      if (enumerator != nullptr) enumerator->Release();
      if (sample_event != nullptr) ::CloseHandle(sample_event);
    };

    bool ok = com.ok() && sample_event != nullptr;
    if (ok) {
      ok = SUCCEEDED(::CoCreateInstance(
               kClsidMMDeviceEnumerator, nullptr, CLSCTX_ALL,
               kIidIMMDeviceEnumerator,
               reinterpret_cast<void**>(&enumerator))) &&
           enumerator != nullptr;
    }
    if (ok) {
      if (!target_input_id.empty()) {
        std::wstring wid;
        ok = win::Utf8ToWide(target_input_id, wid) &&
             SUCCEEDED(enumerator->GetDevice(wid.c_str(), &device)) &&
             device != nullptr;
      } else {
        ok = SUCCEEDED(enumerator->GetDefaultAudioEndpoint(
                 eCapture, eConsole, &device)) &&
             device != nullptr;
      }
    }
    if (ok) {
      DWORD state = 0;
      ok = SUCCEEDED(device->GetState(&state)) && state == DEVICE_STATE_ACTIVE;
    }
    if (ok) {
      ok = SUCCEEDED(device->Activate(kIidIAudioClient, CLSCTX_ALL, nullptr,
                                      reinterpret_cast<void**>(&client))) &&
           client != nullptr;
    }
    uint32_t src_rate = 0;
    uint16_t src_channels = 0;
    bool is_float = false;
    uint16_t bits = 0;
    if (ok) {
      ok = SUCCEEDED(client->GetMixFormat(&mix_fmt)) &&
           InspectWaveFormat(mix_fmt, src_rate, src_channels, is_float, bits);
    }
    if (ok) {
      // 100ms shared-mode event-driven buffer.
      REFERENCE_TIME duration = 1000000;
      ok = SUCCEEDED(client->Initialize(AUDCLNT_SHAREMODE_SHARED,
                                        AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                                        duration, 0, mix_fmt, nullptr));
    }
    if (ok) {
      ok = SUCCEEDED(client->SetEventHandle(sample_event));
    }
    if (ok) {
      ok = SUCCEEDED(client->GetService(kIidIAudioCaptureClient,
                                        reinterpret_cast<void**>(&capture))) &&
           capture != nullptr;
    }
    if (ok) {
      ok = SUCCEEDED(client->Start());
    }

    init_ok->store(ok);
    ::SetEvent(ready_event);

    if (!ok) {
      {
        std::unique_lock<std::mutex> lock(impl_->mu);
        impl_->armed = false;
        impl_->capture_running.store(false);
        impl_->incremental_fifo.SetFault("capture_unavailable");
        impl_->PushEventLocked(
            {"native-capture-unavailable", impl_->capture_epoch, std::nullopt,
             std::nullopt, std::nullopt});
        impl_->NotifyIncrementalWaitersLocked(lock);
      }
      cleanup_com();
      return;
    }

    HANDLE waits[2] = {impl_->capture_stop_event, sample_event};
    while (true) {
      DWORD w = ::WaitForMultipleObjects(2, waits, FALSE, 200);
      if (w == WAIT_OBJECT_0) break;

      UINT32 packet_len = 0;
      while (SUCCEEDED(capture->GetNextPacketSize(&packet_len)) &&
             packet_len > 0) {
        BYTE* data = nullptr;
        UINT32 num_frames = 0;
        DWORD flags = 0;
        HRESULT hr =
            capture->GetBuffer(&data, &num_frames, &flags, nullptr, nullptr);
        if (FAILED(hr)) {
          std::unique_lock<std::mutex> lock(impl_->mu);
          impl_->incremental_fifo.SetFault("capture_unavailable");
          impl_->PushEventLocked(
              {"native-capture-unavailable", impl_->capture_epoch, std::nullopt,
               std::nullopt, std::nullopt});
          impl_->NotifyIncrementalWaitersLocked(lock);
          packet_len = 0;
          break;
        }

        std::vector<int16_t> mono16k;
        if ((flags & AUDCLNT_BUFFERFLAGS_SILENT) != 0 || data == nullptr) {
          size_t out_frames = std::max<size_t>(
              1, static_cast<size_t>(std::llround(
                     static_cast<double>(num_frames) *
                     static_cast<double>(kCaptureSampleRate) /
                     static_cast<double>(src_rate))));
          mono16k.assign(out_frames, 0);
        } else {
          ResampleInterleavedToMono16k(data, num_frames, src_rate, src_channels,
                                       is_float, bits, mono16k);
        }
        capture->ReleaseBuffer(num_frames);

        if (!mono16k.empty()) {
          double sq_sum = 0.0;
          for (int16_t s : mono16k) {
            double n = s < 0 ? static_cast<double>(s) / 32768.0
                             : static_cast<double>(s) / 32767.0;
            sq_sum += n * n;
          }
          double rms = std::sqrt(sq_sum / static_cast<double>(mono16k.size()));

          bool need_barge_stop = false;
          {
            std::unique_lock<std::mutex> lock(impl_->mu);
            if (!impl_->armed) break;
            bool playing = impl_->drain.IsActive();
            bool stream_mode = impl_->incremental_pcm_enabled;
            auto vad_out =
                impl_->vad.ProcessRms(rms, NowMs(), playing, stream_mode);
            if (vad_out.barge_fired) {
              need_barge_stop = true;
              impl_->PushEventLocked(
                  {"barge", impl_->capture_epoch, std::nullopt, std::nullopt,
                   std::nullopt});
            }
            if (vad_out.start_fired) {
              impl_->PushEventLocked(
                  {"speech-start", impl_->capture_epoch, std::nullopt,
                   std::nullopt, std::nullopt});
            }
            if (vad_out.end_fired) {
              impl_->PushEventLocked(
                  {"speech-end", impl_->capture_epoch, std::nullopt,
                   std::nullopt, std::nullopt});
            }
            if (vad_out.clip_cap_fired) {
              impl_->PushEventLocked(
                  {"clip-cap", impl_->capture_epoch, std::nullopt,
                   std::nullopt, std::nullopt});
            }

            if (impl_->incremental_pcm_enabled) {
              impl_->incremental_fifo.PushSamples(mono16k.data(),
                                                  mono16k.size());
              impl_->NotifyIncrementalWaitersLocked(lock);
            } else if (impl_->clip_recording || impl_->recording_oneshot) {
              if (impl_->clip_samples.size() + mono16k.size() >
                  kMaxClipSamples) {
                impl_->clip_overflowed = true;
                impl_->clip_recording = false;
                impl_->clip_samples.clear();
                impl_->PushEventLocked(
                    {"native-clip-overflow", impl_->capture_epoch, std::nullopt,
                     std::nullopt, std::nullopt});
              } else {
                impl_->clip_samples.insert(impl_->clip_samples.end(),
                                           mono16k.begin(), mono16k.end());
              }
            }
          }
          if (need_barge_stop) {
            StopPlayback();
          }
        }
      }
    }

    {
      std::unique_lock<std::mutex> lock(impl_->mu);
      impl_->capture_running.store(false);
      impl_->NotifyIncrementalWaitersLocked(lock);
    }
    cleanup_com();
  });

  DWORD wait_rc = ::WaitForSingleObject(ready_event, 5000);
  if (wait_rc != WAIT_OBJECT_0 || !init_ok->load()) {
    if (impl_->capture_stop_event != nullptr) {
      ::SetEvent(impl_->capture_stop_event);
    }
    if (impl_->capture_thread.joinable()) impl_->capture_thread.join();
    ::CloseHandle(ready_event);
    return "unavailable";
  }
  ::CloseHandle(ready_event);

  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    impl_->PushEventLocked(
        {"armed", impl_->capture_epoch, true, std::nullopt, std::nullopt});
  }
  return "armed";
}

void KinaiyaWasapiAudioEngine::StopArmed() {
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    impl_->armed = false;
    impl_->clip_recording = false;
    impl_->recording_oneshot = false;
    impl_->cleanup_pending = true;
    impl_->PushEventLocked(
        {"armed", std::nullopt, false, std::nullopt, std::nullopt});
  }
  if (impl_->capture_stop_event != nullptr) {
    ::SetEvent(impl_->capture_stop_event);
  }
  if (impl_->capture_thread.joinable()) {
    impl_->capture_thread.join();
  }
  {
    std::unique_lock<std::mutex> lock(impl_->mu);
    impl_->cleanup_pending = false;
    impl_->NotifyIncrementalWaitersLocked(lock);
  }
}

std::string KinaiyaWasapiAudioEngine::BeginClip() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (impl_->incremental_pcm_enabled) return "busy";
  if (!impl_->armed || !impl_->capture_running.load()) return "not-armed";
  if (impl_->clip_recording) return "busy";
  impl_->clip_samples.clear();
  impl_->clip_overflowed = false;
  impl_->clip_recording = true;
  impl_->capture_epoch += 1;
  impl_->vad.ResetActivity(impl_->capture_epoch, NowMs());
  return "clip-recording";
}

FinishClipOutcome KinaiyaWasapiAudioEngine::FinishClip() {
  FinishClipOutcome out;
  std::vector<int16_t> samples;
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    impl_->clip_recording = false;
    if (impl_->clip_overflowed) {
      impl_->clip_overflowed = false;
      impl_->clip_samples.clear();
      out.overflow = true;
      return out;
    }
    samples = std::move(impl_->clip_samples);
    impl_->clip_samples.clear();
  }
  if (!samples.empty()) {
    if (!BuildMono16kPcm16Wav(samples, out.wav_bytes)) {
      out.overflow = true;
    }
  }
  return out;
}

int64_t KinaiyaWasapiAudioEngine::CaptureEpoch() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  return impl_->capture_epoch;
}

std::string KinaiyaWasapiAudioEngine::StartRecording() {
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    if (impl_->incremental_pcm_enabled) return "unavailable";
  }
  std::string status = StartArmed();
  if (status != "armed") return "unavailable";
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    impl_->recording_oneshot = true;
    impl_->clip_recording = true;
    impl_->clip_samples.clear();
    impl_->PushEventLocked(
        {"recording", std::nullopt, true, std::nullopt, std::nullopt});
  }
  return "recording";
}

FinishClipOutcome KinaiyaWasapiAudioEngine::StopRecording() {
  FinishClipOutcome out = FinishClip();
  StopArmed();
  std::lock_guard<std::mutex> lock(impl_->mu);
  impl_->PushEventLocked(
      {"recording", std::nullopt, false, std::nullopt, std::nullopt});
  return out;
}

void KinaiyaWasapiAudioEngine::CancelRecording() {
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    impl_->clip_samples.clear();
    impl_->clip_recording = false;
    impl_->recording_oneshot = false;
  }
  StopArmed();
  std::lock_guard<std::mutex> lock(impl_->mu);
  impl_->PushEventLocked(
      {"recording", std::nullopt, false, std::nullopt, std::nullopt});
}

bool KinaiyaWasapiAudioEngine::ConfigureNativePcmCapture(bool enabled) {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (impl_->armed || impl_->recording_oneshot || impl_->cleanup_pending ||
      impl_->incremental_pcm_enabled || impl_->incremental_fifo.HasSession()) {
    return false;
  }
  impl_->native_pcm_enabled = enabled;
  return true;
}

bool KinaiyaWasapiAudioEngine::ConfigureIncrementalPcmCapture(bool enabled) {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (impl_->armed || impl_->recording_oneshot || impl_->cleanup_pending ||
      impl_->native_pcm_enabled || impl_->incremental_fifo.HasSession()) {
    return false;
  }
  impl_->incremental_pcm_enabled = enabled;
  return true;
}

IncrementalPcmStateSnapshot KinaiyaWasapiAudioEngine::IncrementalPcmState() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  return impl_->incremental_fifo.State(
      impl_->armed && impl_->capture_running.load(), impl_->cleanup_pending);
}

std::optional<IncrementalPcmPacketData>
KinaiyaWasapiAudioEngine::PeekIncrementalPcm() {
  std::unique_lock<std::mutex> lock(impl_->mu);
  bool was_faulted =
      impl_->incremental_fifo
          .State(impl_->armed && impl_->capture_running.load(),
                 impl_->cleanup_pending)
          .fault.has_value();
  auto pkt = impl_->incremental_fifo.Peek(impl_->vad.IsSpeaking());
  if (!was_faulted && !pkt.has_value()) {
    auto after = impl_->incremental_fifo.State(
        impl_->armed && impl_->capture_running.load(), impl_->cleanup_pending);
    if (after.fault.has_value() && *after.fault == "sequence_limit") {
      impl_->PushEventLocked({"stream-pcm-fault", after.capture_epoch,
                              std::nullopt, std::nullopt, *after.fault});
      impl_->NotifyIncrementalWaitersLocked(lock);
    }
  }
  return pkt;
}

bool KinaiyaWasapiAudioEngine::AcknowledgeIncrementalPcm(
    int64_t epoch,
    int64_t sequence,
    int64_t sample_offset,
    int64_t sample_count) {
  std::lock_guard<std::mutex> lock(impl_->mu);
  return impl_->incremental_fifo.Acknowledge(epoch, sequence, sample_offset,
                                             sample_count);
}

std::optional<IncrementalPcmRotationData>
KinaiyaWasapiAudioEngine::RotateIncrementalPcm(
    const IncrementalPcmBoundaryData& expected) {
  std::unique_lock<std::mutex> lock(impl_->mu);
  if (auto replay = impl_->incremental_fifo.MatchingLastRotation(expected);
      replay.has_value()) {
    return replay;
  }
  if (impl_->disposed || !impl_->armed || !impl_->capture_running.load() ||
      impl_->cleanup_pending || !impl_->incremental_pcm_enabled ||
      impl_->incremental_fifo.HasPendingPacket()) {
    return std::nullopt;
  }
  const int64_t candidate_epoch = impl_->capture_epoch + 1;
  auto rot = impl_->incremental_fifo.Rotate(expected, candidate_epoch);
  if (!rot.has_value()) {
    return std::nullopt;
  }
  impl_->capture_epoch = candidate_epoch;
  impl_->NotifyIncrementalWaitersLocked(lock);
  return rot;
}

bool KinaiyaWasapiAudioEngine::ReleaseIncrementalPcm(int64_t epoch) {
  std::unique_lock<std::mutex> lock(impl_->mu);
  if (!impl_->incremental_fifo.Epoch().has_value() ||
      *impl_->incremental_fifo.Epoch() != epoch) {
    return false;
  }
  if (impl_->armed || impl_->capture_running.load() || impl_->cleanup_pending) {
    return false;
  }
  impl_->incremental_fifo.Clear();
  impl_->NotifyIncrementalWaitersLocked(lock);
  return true;
}

std::optional<bool> KinaiyaWasapiAudioEngine::IncrementalUserSpeaking(
    int64_t epoch) {
  std::lock_guard<std::mutex> lock(impl_->mu);
  auto fifo_epoch = impl_->incremental_fifo.Epoch();
  auto snap = impl_->incremental_fifo.State(
      impl_->armed && impl_->capture_running.load(), impl_->cleanup_pending);
  if (!impl_->incremental_pcm_enabled || !fifo_epoch.has_value() ||
      *fifo_epoch != epoch || !snap.active || snap.fault.has_value() ||
      impl_->cleanup_pending) {
    return std::nullopt;
  }
  return impl_->vad.IsSpeaking();
}

void KinaiyaWasapiAudioEngine::WaitIncrementalPcmAsync(
    int64_t epoch,
    std::function<void(const IncrementalPcmStateSnapshot&)> callback) {
  std::unique_lock<std::mutex> lock(impl_->mu);
  auto fifo_epoch = impl_->incremental_fifo.Epoch();
  auto snap = impl_->incremental_fifo.State(
      impl_->armed && impl_->capture_running.load(), impl_->cleanup_pending);
  if (!fifo_epoch.has_value() || *fifo_epoch != epoch ||
      snap.buffered_samples > 0 || snap.fault.has_value() || !snap.active) {
    if (callback) {
      lock.unlock();
      callback(snap);
    }
    return;
  }
  impl_->incremental_waiters.push_back(std::move(callback));
}

void KinaiyaWasapiAudioEngine::ConfigureVadEndSilence(int end_silence_ms) {
  std::lock_guard<std::mutex> lock(impl_->mu);
  VadConfig cfg = impl_->vad.Config();
  cfg.end_silence_ms = std::max(400, std::min(5000, end_silence_ms));
  impl_->vad.Configure(cfg);
}

bool KinaiyaWasapiAudioEngine::ConfigureVadSettings(const VadConfig& cfg,
                                                    VadConfig& applied_out) {
  if (!cfg.IsValid()) return false;
  std::lock_guard<std::mutex> lock(impl_->mu);
  impl_->vad.Configure(cfg);
  applied_out = impl_->vad.Config();
  return true;
}

bool KinaiyaWasapiAudioEngine::RecalibrateVad() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (!impl_->vad.Config().adaptive) return false;
  impl_->vad.QueueNoiseCalibration();
  return true;
}

bool KinaiyaWasapiAudioEngine::QueuePcm(const std::string& base64_pcm16,
                                        int sample_rate) {
  if (sample_rate <= 0 || sample_rate > 192000) return false;
  std::vector<uint8_t> raw;
  if (!Base64Decode(base64_pcm16, raw) || raw.size() < 2 ||
      (raw.size() % 2) != 0) {
    return false;
  }
  const size_t n = raw.size() / 2;
  std::vector<int16_t> samples(n);
  for (size_t i = 0; i < n; ++i) {
    uint16_t u = static_cast<uint16_t>(raw[2 * i]) |
                 (static_cast<uint16_t>(raw[2 * i + 1]) << 8);
    samples[i] = static_cast<int16_t>(u);
  }

  std::string target_output_id;
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    if (impl_->disposed || impl_->output_failed) return false;
    target_output_id = impl_->selected_output_id;
  }
  if (!target_output_id.empty() &&
      !EndpointExistsAndActive(eRender, target_output_id)) {
    std::lock_guard<std::mutex> lock(impl_->mu);
    impl_->output_failed = true;
    impl_->PushEventLocked(
        {"audio_output", std::nullopt, std::nullopt, "unavailable",
         std::nullopt});
    return false;
  }

  // Ensure playback render thread is running.
  if (!impl_->playback_thread_running.load()) {
    if (impl_->playback_thread.joinable()) impl_->playback_thread.join();
    if (impl_->playback_stop_event != nullptr) {
      ::ResetEvent(impl_->playback_stop_event);
    }
    impl_->playback_thread_running.store(true);
    impl_->playback_thread = std::thread([this]() {
      ScopedComInit com(COINIT_MULTITHREADED);
      IMMDeviceEnumerator* enumerator = nullptr;
      IMMDevice* device = nullptr;
      IAudioClient* client = nullptr;
      IAudioRenderClient* render = nullptr;
      IAudioClock* clock = nullptr;
      WAVEFORMATEX* mix_fmt = nullptr;
      HANDLE render_event = ::CreateEventW(nullptr, FALSE, FALSE, nullptr);

      uint32_t dst_rate = 48000;
      uint16_t dst_channels = 2;
      bool dst_float = true;
      uint16_t dst_bits = 32;
      UINT32 buffer_frames = 0;
      UINT64 clock_freq = 0;
      std::vector<uint8_t> staged_bytes;
      size_t staged_offset = 0;

      auto close_render = [&]() {
        if (clock != nullptr) {
          clock->Release();
          clock = nullptr;
        }
        if (render != nullptr) {
          render->Release();
          render = nullptr;
        }
        if (client != nullptr) {
          client->Stop();
          client->Release();
          client = nullptr;
        }
        if (mix_fmt != nullptr) {
          ::CoTaskMemFree(mix_fmt);
          mix_fmt = nullptr;
        }
        if (device != nullptr) {
          device->Release();
          device = nullptr;
        }
      };

      auto open_render = [&](const std::string& output_id) -> bool {
        close_render();
        if (!com.ok()) return false;
        if (enumerator == nullptr) {
          if (FAILED(::CoCreateInstance(
                  kClsidMMDeviceEnumerator, nullptr, CLSCTX_ALL,
                  kIidIMMDeviceEnumerator,
                  reinterpret_cast<void**>(&enumerator))) ||
              enumerator == nullptr) {
            return false;
          }
        }
        if (!output_id.empty()) {
          std::wstring wid;
          if (!win::Utf8ToWide(output_id, wid) ||
              FAILED(enumerator->GetDevice(wid.c_str(), &device)) ||
              device == nullptr) {
            return false;
          }
        } else {
          if (FAILED(enumerator->GetDefaultAudioEndpoint(eRender, eConsole,
                                                         &device)) ||
              device == nullptr) {
            return false;
          }
        }
        DWORD st = 0;
        if (FAILED(device->GetState(&st)) || st != DEVICE_STATE_ACTIVE) {
          return false;
        }
        if (FAILED(device->Activate(kIidIAudioClient, CLSCTX_ALL, nullptr,
                                    reinterpret_cast<void**>(&client))) ||
            client == nullptr) {
          return false;
        }
        if (FAILED(client->GetMixFormat(&mix_fmt)) ||
            !InspectWaveFormat(mix_fmt, dst_rate, dst_channels, dst_float,
                               dst_bits)) {
          return false;
        }
        if (FAILED(client->Initialize(AUDCLNT_SHAREMODE_SHARED,
                                      AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                                      1000000, 0, mix_fmt, nullptr))) {
          return false;
        }
        if (FAILED(client->SetEventHandle(render_event)) ||
            FAILED(client->GetBufferSize(&buffer_frames)) ||
            FAILED(client->GetService(kIidIAudioRenderClient,
                                      reinterpret_cast<void**>(&render))) ||
            render == nullptr) {
          return false;
        }
        if (SUCCEEDED(client->GetService(kIidIAudioClock,
                                         reinterpret_cast<void**>(&clock))) &&
            clock != nullptr) {
          if (FAILED(clock->GetFrequency(&clock_freq)) || clock_freq == 0) {
            clock->Release();
            clock = nullptr;
          }
        }
        return SUCCEEDED(client->Start());
      };

      HANDLE waits[3] = {impl_->playback_stop_event, impl_->playback_wake_event,
                         render_event};
      while (true) {
        DWORD w = ::WaitForMultipleObjects(3, waits, FALSE, 20);
        if (w == WAIT_OBJECT_0) break;

        if (impl_->playback_restart_requested.exchange(false)) {
          staged_bytes.clear();
          staged_offset = 0;
          close_render();
        }

        std::string out_id;
        bool need_work = false;
        {
          std::lock_guard<std::mutex> lock(impl_->mu);
          out_id = impl_->selected_output_id;
          need_work = !impl_->playback_queue.empty() || impl_->drain.IsActive();
        }

        if (!need_work && staged_offset >= staged_bytes.size()) {
          if (client != nullptr) {
            close_render();
          }
          continue;
        }

        auto read_clock = [&](uint64_t& frames_out) -> bool {
          if (clock == nullptr || clock_freq == 0) return false;
          UINT64 pos = 0;
          if (FAILED(clock->GetPosition(&pos, nullptr))) return false;
          frames_out = static_cast<uint64_t>(
              (static_cast<double>(pos) / static_cast<double>(clock_freq)) *
              static_cast<double>(dst_rate));
          return true;
        };

        if (client == nullptr) {
          if (!open_render(out_id)) {
            std::unique_lock<std::mutex> lock(impl_->mu);
            impl_->playback_queue.clear();
            impl_->drain.MarkStopped();
            impl_->current_playback_rms = 0.0;
            impl_->output_failed = true;
            impl_->PushEventLocked(
                {"playback", std::nullopt, false, std::nullopt, std::nullopt});
            impl_->ResolvePlaybackWaitersLocked(lock, "stopped");
            close_render();
            continue;
          }
        }

        // Convert any pending software queue chunks into render format bytes.
        {
          std::lock_guard<std::mutex> lock(impl_->mu);
          while (!impl_->playback_queue.empty()) {
            auto chunk = std::move(impl_->playback_queue.front());
            impl_->playback_queue.pop_front();
            std::vector<uint8_t> converted;
            if (ResampleMono16ToRenderFormat(
                    chunk.samples.data(), chunk.samples.size(),
                    chunk.sample_rate, dst_rate, dst_channels, dst_float,
                    dst_bits, converted)) {
              const size_t frame_bytes = dst_channels * (dst_bits / 8);
              const uint64_t new_frames = converted.size() / frame_bytes;
              impl_->drain.OnChunkConverted(new_frames);
              if (staged_offset == staged_bytes.size()) {
                staged_bytes = std::move(converted);
                staged_offset = 0;
              } else {
                staged_bytes.insert(staged_bytes.end(), converted.begin(),
                                    converted.end());
              }
            } else {
              impl_->drain.OnChunkConverted(0);
            }
          }
        }

        UINT32 padding = 0;
        if (FAILED(client->GetCurrentPadding(&padding))) {
          std::unique_lock<std::mutex> lock(impl_->mu);
          impl_->playback_queue.clear();
          impl_->drain.MarkStopped();
          impl_->current_playback_rms = 0.0;
          impl_->ResolvePlaybackWaitersLocked(lock, "stopped");
          close_render();
          continue;
        }

        const UINT32 available =
            (buffer_frames > padding) ? (buffer_frames - padding) : 0;
        const size_t frame_bytes = dst_channels * (dst_bits / 8);
        const size_t staged_frames =
            (staged_bytes.size() - staged_offset) / frame_bytes;

        if (available > 0 && staged_frames > 0) {
          uint64_t pre_clock_frames = 0;
          bool pre_clock_ok = read_clock(pre_clock_frames);

          const UINT32 to_write =
              static_cast<UINT32>(std::min<size_t>(available, staged_frames));
          BYTE* dst = nullptr;
          if (SUCCEEDED(render->GetBuffer(to_write, &dst)) && dst != nullptr) {
            const size_t copy_bytes = to_write * frame_bytes;
            std::memcpy(dst, staged_bytes.data() + staged_offset, copy_bytes);

            // Track RMS of the rendered window.
            double sq = 0.0;
            for (UINT32 f = 0; f < to_write; ++f) {
              float s = ReadSampleNormalized(
                  staged_bytes.data() + staged_offset + f * frame_bytes,
                  dst_float, dst_bits);
              sq += static_cast<double>(s) * static_cast<double>(s);
            }
            double rms = std::sqrt(sq / static_cast<double>(to_write));

            render->ReleaseBuffer(to_write, 0);
            staged_offset += copy_bytes;
            if (staged_offset == staged_bytes.size()) {
              staged_bytes.clear();
              staged_offset = 0;
            }
            std::lock_guard<std::mutex> lock(impl_->mu);
            // Latch clock baseline when render begins writing frames so clips
            // longer than the 100ms WASAPI buffer measure true elapsed frames.
            impl_->drain.SyncClockBaseline(pre_clock_frames, pre_clock_ok);
            impl_->drain.OnFramesWrittenToRenderBuffer(to_write);
            impl_->current_playback_rms = std::min(1.0, rms);
          }
        }

        // Re-read padding and IAudioClock to determine hardware drain.
        UINT32 post_padding = 0;
        if (FAILED(client->GetCurrentPadding(&post_padding))) {
          post_padding = 0;
        }
        uint64_t clock_frames = 0;
        bool clock_ok = read_clock(clock_frames);

        std::unique_lock<std::mutex> lock(impl_->mu);
        if (impl_->playback_queue.empty() &&
            staged_offset >= staged_bytes.size()) {
          DrainTransition tr =
              impl_->drain.EvaluateDrain(post_padding, clock_frames, clock_ok);
          if (tr == DrainTransition::kDrained) {
            impl_->current_playback_rms = 0.0;
            impl_->PushEventLocked(
                {"playback", std::nullopt, false, std::nullopt, std::nullopt});
            impl_->ResolvePlaybackWaitersLocked(lock, "done");
          }
        }
      }

      close_render();
      if (enumerator != nullptr) enumerator->Release();
      if (render_event != nullptr) ::CloseHandle(render_event);
      impl_->playback_thread_running.store(false);
    });
  }

  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    bool was_playing = impl_->drain.IsActive();
    if (!was_playing) {
      impl_->drain.StartNewGeneration();
      impl_->PushEventLocked(
          {"playback", std::nullopt, true, std::nullopt, std::nullopt});
    }
    impl_->drain.OnChunkEnqueued();  // Pre-marks active immediately.
    impl_->playback_queue.push_back(
        {std::move(samples), static_cast<uint32_t>(sample_rate)});
  }
  if (impl_->playback_wake_event != nullptr) {
    ::SetEvent(impl_->playback_wake_event);
  }
  return true;
}

void KinaiyaWasapiAudioEngine::AwaitPlaybackAsync(
    std::function<void(const std::string&)> callback) {
  std::unique_lock<std::mutex> lock(impl_->mu);
  if (!impl_->drain.IsActive() && impl_->playback_queue.empty()) {
    if (callback) {
      lock.unlock();
      callback("idle");
    }
    return;
  }
  impl_->playback_waiters.push_back(std::move(callback));
}

void KinaiyaWasapiAudioEngine::StopPlayback() {
  {
    std::unique_lock<std::mutex> lock(impl_->mu);
    impl_->playback_queue.clear();
    impl_->current_playback_rms = 0.0;
    DrainTransition tr = impl_->drain.MarkStopped();
    impl_->playback_restart_requested.store(true);
    if (tr == DrainTransition::kStopped) {
      impl_->PushEventLocked(
          {"playback", std::nullopt, false, std::nullopt, std::nullopt});
    }
    impl_->ResolvePlaybackWaitersLocked(lock, "stopped");
  }
  if (impl_->playback_wake_event != nullptr) {
    ::SetEvent(impl_->playback_wake_event);
  }
}

bool KinaiyaWasapiAudioEngine::IsPlaying() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  return impl_->drain.IsActive() || !impl_->playback_queue.empty();
}

MouthSnapshot KinaiyaWasapiAudioEngine::GetMouthFrame() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (!impl_->drain.IsActive()) return {0.0, "", false};
  double open = std::min(1.0, impl_->current_playback_rms * 3.0);
  return {open, "", true};
}

PlaybackSnapshot KinaiyaWasapiAudioEngine::GetPlaybackFrame() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  if (!impl_->drain.IsActive()) return {0.0, false};
  return {impl_->current_playback_rms, true};
}

std::vector<BridgeEvent> KinaiyaWasapiAudioEngine::PollBridgeEvents() {
  std::lock_guard<std::mutex> lock(impl_->mu);
  auto out = std::move(impl_->events);
  impl_->events.clear();
  return out;
}

void KinaiyaWasapiAudioEngine::Dispose() {
  {
    std::lock_guard<std::mutex> lock(impl_->mu);
    if (impl_->disposed) return;
    impl_->disposed = true;
  }
  if (impl_->watcher_stop_event != nullptr) {
    ::SetEvent(impl_->watcher_stop_event);
  }
  if (impl_->watcher_thread.joinable()) {
    impl_->watcher_thread.join();
  }
  StopArmed();
  StopPlayback();
  if (impl_->playback_stop_event != nullptr) {
    ::SetEvent(impl_->playback_stop_event);
  }
  if (impl_->playback_thread.joinable()) {
    impl_->playback_thread.join();
  }
  std::lock_guard<std::mutex> lock(impl_->mu);
  impl_->selected_input_id.clear();
  impl_->selected_output_id.clear();
  impl_->output_failed = false;
  impl_->events.clear();
}

}  // namespace kinaiya::audio

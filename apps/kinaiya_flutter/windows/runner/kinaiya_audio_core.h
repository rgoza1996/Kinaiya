#ifndef KINAIYA_AUDIO_CORE_H_
#define KINAIYA_AUDIO_CORE_H_

#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

namespace kinaiya::audio {

inline constexpr uint32_t kCaptureSampleRate = 16000;
inline constexpr size_t kMaxClipSamples = 480000;          // 30s at 16kHz
inline constexpr size_t kMaxIncrementalSamples = 960000;   // 60s at 16kHz
inline constexpr size_t kMaxIncrementalChunkSamples = 16000;
inline constexpr uint64_t kMaxIncrementalSequence = 99999;

// Base64 helpers (strict RFC 4648 decode).
std::string Base64Encode(const uint8_t* data, size_t size);
bool Base64Decode(std::string_view encoded, std::vector<uint8_t>& out);

// Builds a canonical 44-byte RIFF/WAVE mono 16kHz PCM16 WAV file.
// Returns false if samples is empty or exceeds kMaxClipSamples.
bool BuildMono16kPcm16Wav(const std::vector<int16_t>& samples,
                          std::vector<uint8_t>& wav_out);

// Converts interleaved PCM (float32, int16, int24, or int32) at `src_rate`
// and `src_channels` into mono 16kHz PCM16 samples.
bool ResampleInterleavedToMono16k(const uint8_t* data,
                                  size_t frame_count,
                                  uint32_t src_rate,
                                  uint16_t src_channels,
                                  bool is_float,
                                  uint16_t bits_per_sample,
                                  std::vector<int16_t>& out);

// Resamples mono PCM16 at `src_rate` into interleaved render device format.
bool ResampleMono16ToRenderFormat(const int16_t* src,
                                  size_t src_frames,
                                  uint32_t src_rate,
                                  uint32_t dst_rate,
                                  uint16_t dst_channels,
                                  bool dst_float,
                                  uint16_t dst_bits,
                                  std::vector<uint8_t>& dst_out);

struct AudioEndpointInfo {
  std::string id;
  std::string label;
  bool selected = false;
};

struct BridgeEvent {
  std::string type;
  std::optional<int64_t> epoch;
  std::optional<bool> active;
  std::optional<std::string> status;
  std::optional<std::string> reason;
};

struct VadConfig {
  bool adaptive = true;
  std::string sensitivity = "balanced";  // "low" | "balanced" | "high"
  int min_speech_ms = 300;
  int barge_ms = 220;
  int end_silence_ms = 1500;

  bool IsValid() const;
};

struct IncrementalPcmStateSnapshot {
  std::optional<int64_t> capture_epoch;
  int64_t sample_rate = 16000;
  int64_t buffered_samples = 0;
  int64_t received_samples = 0;
  int64_t sample_offset = 0;
  int64_t next_sequence = 1;
  bool active = false;
  std::optional<std::string> fault;
  bool cleanup_pending = false;
  int64_t max_stream_samples = kMaxIncrementalSamples;
  int64_t max_chunk_samples = kMaxIncrementalChunkSamples;
};

struct IncrementalPcmPacketData {
  int64_t capture_epoch = 0;
  int64_t sequence = 1;
  int64_t sample_offset = 0;
  int64_t sample_count = 0;
  int64_t sample_rate = 16000;
  bool user_speaking = false;
  std::string pcm16_base64;
};

struct IncrementalPcmBoundaryData {
  int64_t capture_epoch = 0;
  int64_t next_sequence = 1;
  int64_t sample_offset = 0;
};

struct IncrementalPcmRotationData {
  std::string schema_version = "1.0";
  std::string protocol = "browser_pcm_segment_v1";
  IncrementalPcmBoundaryData original;
  int64_t capture_epoch = 0;
};

struct IncrementalPcmIdentityData {
  int64_t capture_epoch = 0;
  int64_t sequence = 1;
  int64_t sample_offset = 0;
  int64_t sample_count = 0;
};

class IncrementalPcmFifo {
 public:
  void Reset(int64_t new_epoch);
  void Clear();
  bool HasSession() const;
  std::optional<int64_t> Epoch() const;

  // Appends 16kHz mono PCM16 samples; enforces 960000-sample cap.
  void PushSamples(const int16_t* samples, size_t count);
  void SetFault(const std::string& fault_code);

  IncrementalPcmStateSnapshot State(bool active, bool cleanup_pending) const;
  // Returns the pinned pending packet, or builds & pins a new packet if none
  // is pending. Records a "sequence_limit" fault when next_sequence_ exceeds
  // kMaxIncrementalSequence.
  std::optional<IncrementalPcmPacketData> Peek(bool user_speaking);
  bool Acknowledge(int64_t epoch,
                   int64_t sequence,
                   int64_t sample_offset,
                   int64_t sample_count);
  bool HasPendingPacket() const { return pending_.has_value(); }
  std::optional<IncrementalPcmRotationData> MatchingLastRotation(
      const IncrementalPcmBoundaryData& expected) const;
  std::optional<IncrementalPcmRotationData> Rotate(
      const IncrementalPcmBoundaryData& expected,
      int64_t new_epoch);

 private:
  std::optional<int64_t> epoch_;
  std::vector<int16_t> buffer_;
  int64_t received_samples_ = 0;
  int64_t sample_offset_ = 0;
  int64_t next_sequence_ = 1;
  std::optional<std::string> fault_;
  std::optional<IncrementalPcmPacketData> pending_;
  std::optional<IncrementalPcmIdentityData> acknowledged_;
  std::optional<IncrementalPcmRotationData> last_rotation_;
};

class AdaptiveVadTracker {
 public:
  void Configure(const VadConfig& cfg);
  VadConfig Config() const { return config_; }
  void QueueNoiseCalibration();
  void ResetActivity(int64_t epoch, uint64_t now_ms);

  struct SampleOutput {
    bool speaking = false;
    bool start_fired = false;
    bool end_fired = false;
    bool barge_fired = false;
    bool clip_cap_fired = false;
  };

  SampleOutput ProcessRms(double rms,
                          uint64_t now_ms,
                          bool playback_active,
                          bool stream_or_window_mode);
  bool IsSpeaking() const { return speaking_; }

 private:
  VadConfig config_;
  double noise_ = 0.015;
  bool calibration_pending_ = true;
  uint64_t calibrating_until_ms_ = 0;
  uint64_t last_idle_recal_ms_ = 0;
  std::vector<double> noise_samples_;
  std::vector<double> idle_noise_samples_;

  int64_t epoch_ = 0;
  bool speaking_ = false;
  uint64_t voice_since_ms_ = 0;
  uint64_t last_voice_ms_ = 0;
  uint64_t barge_since_ms_ = 0;
  bool barged_ = false;
  uint64_t clip_start_ms_ = 0;
  bool cap_fired_ = false;

  void UpdateNoise(double level, uint64_t now_ms, bool playback_active);
};

// Pure render-drain state machine so WASAPI buffer drain + IAudioClock
// completion semantics can be unit-tested independently of audio hardware.
enum class DrainTransition {
  kIdle,
  kPlaying,
  kDrained,
  kStopped,
};

class PlaybackDrainTracker {
 public:
  uint64_t StartNewGeneration();
  uint64_t Generation() const { return generation_; }
  bool IsActive() const { return active_; }

  void OnChunkEnqueued();
  void OnChunkConverted(uint64_t device_frames);
  void OnFramesQueued(uint64_t device_frames);
  void SyncClockBaseline(uint64_t clock_frames_played, bool clock_supported);
  void OnFramesWrittenToRenderBuffer(uint64_t device_frames);

  // Evaluates whether all queued frames have both drained from the WASAPI
  // render buffer (`current_padding == 0`) AND passed through the audio clock
  // (`clock_frames_played >= frames_written`). If a driver reports
  // `clock_supported == false`, requires two consecutive zero-padding
  // drain observations after all queued frames are written.
  DrainTransition EvaluateDrain(uint32_t current_padding,
                                uint64_t clock_frames_played,
                                bool clock_supported);

  DrainTransition MarkStopped();

 private:
  uint64_t generation_ = 0;
  bool active_ = false;
  uint64_t pending_chunks_ = 0;
  uint64_t frames_queued_ = 0;
  uint64_t frames_written_ = 0;
  uint64_t baseline_clock_frames_ = 0;
  bool has_clock_baseline_ = false;
  int zero_padding_polls_ = 0;
};

struct FinishClipOutcome {
  bool overflow = false;
  bool unavailable = false;
  std::vector<uint8_t> wav_bytes;
};

struct MouthSnapshot {
  double openness = 0.0;
  std::string viseme;
  bool active = false;
};

struct PlaybackSnapshot {
  double rms = 0.0;
  bool active = false;
};

// Complete WASAPI audio engine backing KinaiyaWasapiAudioPlugin.
// Never opens any capture device during construction or device discovery.
class KinaiyaWasapiAudioEngine {
 public:
  KinaiyaWasapiAudioEngine();
  ~KinaiyaWasapiAudioEngine();

  KinaiyaWasapiAudioEngine(const KinaiyaWasapiAudioEngine&) = delete;
  KinaiyaWasapiAudioEngine& operator=(const KinaiyaWasapiAudioEngine&) = delete;

  bool AvailableMic();
  bool AvailablePlayback();

  // Discovery & explicit device routing (never acquires a microphone).
  bool ListAudioInputs(std::vector<AudioEndpointInfo>& out);
  std::string SelectAudioInput(const std::string& opaque_id);
  std::string UseDefaultAudioInput();

  bool ListAudioOutputs(std::vector<AudioEndpointInfo>& out);
  std::string SelectAudioOutput(const std::string& opaque_id);
  std::string UseDefaultAudioOutput();

  // Armed capture & clip lifecycle.
  std::string StartArmed();
  void StopArmed();
  std::string BeginClip();
  FinishClipOutcome FinishClip();
  int64_t CaptureEpoch();

  // One-shot recording (Tell button).
  std::string StartRecording();
  FinishClipOutcome StopRecording();
  void CancelRecording();

  // Native PCM & Incremental PCM configuration/access.
  bool ConfigureNativePcmCapture(bool enabled);
  bool ConfigureIncrementalPcmCapture(bool enabled);
  IncrementalPcmStateSnapshot IncrementalPcmState();
  std::optional<IncrementalPcmPacketData> PeekIncrementalPcm();
  bool AcknowledgeIncrementalPcm(int64_t epoch,
                                 int64_t sequence,
                                 int64_t sample_offset,
                                 int64_t sample_count);
  std::optional<IncrementalPcmRotationData> RotateIncrementalPcm(
      const IncrementalPcmBoundaryData& expected);
  bool ReleaseIncrementalPcm(int64_t epoch);
  std::optional<bool> IncrementalUserSpeaking(int64_t epoch);
  void WaitIncrementalPcmAsync(
      int64_t epoch,
      std::function<void(const IncrementalPcmStateSnapshot&)> callback);

  // VAD configuration.
  void ConfigureVadEndSilence(int end_silence_ms);
  bool ConfigureVadSettings(const VadConfig& cfg, VadConfig& applied_out);
  bool RecalibrateVad();

  // Playback & render-drain synchronization.
  bool QueuePcm(const std::string& base64_pcm16, int sample_rate);
  void AwaitPlaybackAsync(std::function<void(const std::string&)> callback);
  void StopPlayback();
  bool IsPlaying();
  MouthSnapshot GetMouthFrame();
  PlaybackSnapshot GetPlaybackFrame();

  // Event draining & shutdown.
  std::vector<BridgeEvent> PollBridgeEvents();
  void Dispose();

  // Called internally by IMMNotificationClient when endpoint topology changes.
  void OnEndpointRemovedOrDisabled(const std::string& endpoint_id);

 private:
  struct Impl;
  std::unique_ptr<Impl> impl_;
};

}  // namespace kinaiya::audio

#endif  // KINAIYA_AUDIO_CORE_H_

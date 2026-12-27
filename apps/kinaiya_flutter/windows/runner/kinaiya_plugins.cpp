#include "kinaiya_plugins.h"

#include <flutter/encodable_value.h>
#include <flutter/method_channel.h>
#include <flutter/plugin_registrar_windows.h>
#include <flutter/standard_method_codec.h>

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <atomic>
#include <condition_variable>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "kinaiya_audio_core.h"
#include "kinaiya_device_credential.h"
#include "kinaiya_distribution.h"
#include "kinaiya_host_bridge.h"
#include "kinaiya_presentation_storage.h"

namespace {

using flutter::EncodableList;
using flutter::EncodableMap;
using flutter::EncodableValue;
using MethodResultPtr = std::unique_ptr<flutter::MethodResult<EncodableValue>>;

constexpr UINT kWmDispatchTask = WM_APP + 0x41;

// Marshals background-worker completions back onto the platform (UI) thread.
class PlatformDispatcher {
 public:
  PlatformDispatcher() {
    WNDCLASSW wc{};
    wc.lpfnWndProc = &PlatformDispatcher::WndProc;
    wc.hInstance = ::GetModuleHandleW(nullptr);
    wc.lpszClassName = L"KinaiyaPlatformDispatcher";
    ::RegisterClassW(&wc);
    hwnd_ = ::CreateWindowExW(
        0, wc.lpszClassName, L"", 0, 0, 0, 0, 0, HWND_MESSAGE, nullptr,
        wc.hInstance, this);
  }

  ~PlatformDispatcher() {
    alive_->store(false);
    if (hwnd_ != nullptr) {
      ::DestroyWindow(hwnd_);
      hwnd_ = nullptr;
    }
    std::lock_guard<std::mutex> lock(mu_);
    tasks_.clear();
  }

  PlatformDispatcher(const PlatformDispatcher&) = delete;
  PlatformDispatcher& operator=(const PlatformDispatcher&) = delete;

  void Post(std::function<void()> task) {
    if (!alive_->load() || hwnd_ == nullptr) return;
    {
      std::lock_guard<std::mutex> lock(mu_);
      tasks_.push_back(std::move(task));
    }
    ::PostMessageW(hwnd_, kWmDispatchTask, 0, 0);
  }

  std::shared_ptr<std::atomic<bool>> AliveToken() const { return alive_; }

 private:
  static LRESULT CALLBACK WndProc(HWND hwnd,
                                  UINT msg,
                                  WPARAM wparam,
                                  LPARAM lparam) {
    if (msg == WM_NCCREATE) {
      const auto* cs = reinterpret_cast<const CREATESTRUCTW*>(lparam);
      ::SetWindowLongPtrW(hwnd, GWLP_USERDATA,
                          reinterpret_cast<LONG_PTR>(cs->lpCreateParams));
      return TRUE;
    }
    auto* self = reinterpret_cast<PlatformDispatcher*>(
        ::GetWindowLongPtrW(hwnd, GWLP_USERDATA));
    if (self != nullptr && msg == kWmDispatchTask) {
      self->Drain();
      return 0;
    }
    return ::DefWindowProcW(hwnd, msg, wparam, lparam);
  }

  void Drain() {
    std::deque<std::function<void()>> batch;
    {
      std::lock_guard<std::mutex> lock(mu_);
      batch.swap(tasks_);
    }
    for (auto& fn : batch) {
      if (!alive_->load()) break;
      if (fn) fn();
    }
  }

  HWND hwnd_ = nullptr;
  std::mutex mu_;
  std::deque<std::function<void()>> tasks_;
  std::shared_ptr<std::atomic<bool>> alive_ =
      std::make_shared<std::atomic<bool>>(true);
};

// Simple single-thread FIFO background worker with optional admission cap.
class SerialWorker {
 public:
  explicit SerialWorker(size_t max_pending) : max_pending_(max_pending) {
    thread_ = std::thread([this]() { Run(); });
  }

  ~SerialWorker() {
    {
      std::lock_guard<std::mutex> lock(mu_);
      stopping_ = true;
    }
    cv_.notify_all();
    if (thread_.joinable()) thread_.join();
  }

  bool Submit(std::function<void()> job) {
    {
      std::lock_guard<std::mutex> lock(mu_);
      if (stopping_ || in_flight_ >= max_pending_) return false;
      ++in_flight_;
      jobs_.push_back(std::move(job));
    }
    cv_.notify_one();
    return true;
  }

 private:
  void Run() {
    while (true) {
      std::function<void()> job;
      {
        std::unique_lock<std::mutex> lock(mu_);
        cv_.wait(lock, [this]() { return stopping_ || !jobs_.empty(); });
        if (stopping_ && jobs_.empty()) return;
        job = std::move(jobs_.front());
        jobs_.pop_front();
      }
      if (job) job();
      {
        std::lock_guard<std::mutex> lock(mu_);
        if (in_flight_ > 0) --in_flight_;
      }
    }
  }

  size_t max_pending_;
  std::mutex mu_;
  std::condition_variable cv_;
  std::deque<std::function<void()>> jobs_;
  size_t in_flight_ = 0;
  bool stopping_ = false;
  std::thread thread_;
};

const EncodableValue* MapLookup(const EncodableMap& map, const char* key) {
  auto it = map.find(EncodableValue(std::string(key)));
  if (it == map.end()) return nullptr;
  return &it->second;
}

std::optional<int64_t> GetInt64Field(const EncodableMap& map, const char* key) {
  const EncodableValue* v = MapLookup(map, key);
  if (v == nullptr) return std::nullopt;
  if (const auto* i32 = std::get_if<int32_t>(v)) {
    return static_cast<int64_t>(*i32);
  }
  if (const auto* i64 = std::get_if<int64_t>(v)) {
    return *i64;
  }
  return std::nullopt;
}

std::optional<bool> GetBoolField(const EncodableMap& map, const char* key) {
  const EncodableValue* v = MapLookup(map, key);
  if (v == nullptr) return std::nullopt;
  if (const auto* b = std::get_if<bool>(v)) return *b;
  return std::nullopt;
}

std::optional<std::string> GetStringField(const EncodableMap& map,
                                          const char* key) {
  const EncodableValue* v = MapLookup(map, key);
  if (v == nullptr) return std::nullopt;
  if (const auto* s = std::get_if<std::string>(v)) return *s;
  return std::nullopt;
}

EncodableMap EncodeIncrementalState(
    const kinaiya::audio::IncrementalPcmStateSnapshot& s) {
  EncodableMap m;
  m[EncodableValue("capture_epoch")] =
      s.capture_epoch.has_value() ? EncodableValue(*s.capture_epoch)
                                  : EncodableValue();
  m[EncodableValue("sample_rate")] = EncodableValue(s.sample_rate);
  m[EncodableValue("buffered_samples")] = EncodableValue(s.buffered_samples);
  m[EncodableValue("received_samples")] = EncodableValue(s.received_samples);
  m[EncodableValue("sample_offset")] = EncodableValue(s.sample_offset);
  m[EncodableValue("next_sequence")] = EncodableValue(s.next_sequence);
  m[EncodableValue("active")] = EncodableValue(s.active);
  m[EncodableValue("fault")] =
      s.fault.has_value() ? EncodableValue(*s.fault) : EncodableValue();
  m[EncodableValue("cleanup_pending")] = EncodableValue(s.cleanup_pending);
  m[EncodableValue("max_stream_samples")] =
      EncodableValue(s.max_stream_samples);
  m[EncodableValue("max_chunk_samples")] = EncodableValue(s.max_chunk_samples);
  return m;
}

EncodableMap EncodeEndpointList(
    const std::vector<kinaiya::audio::AudioEndpointInfo>& list) {
  EncodableList devices;
  for (const auto& ep : list) {
    EncodableMap item;
    item[EncodableValue("id")] = EncodableValue(ep.id);
    item[EncodableValue("label")] = EncodableValue(ep.label);
    item[EncodableValue("selected")] = EncodableValue(ep.selected);
    devices.push_back(EncodableValue(std::move(item)));
  }
  EncodableMap out;
  out[EncodableValue("supported")] = EncodableValue(true);
  out[EncodableValue("devices")] = EncodableValue(std::move(devices));
  return out;
}

// 1. KinaiyaDeviceCredentialPlugin
class KinaiyaDeviceCredentialPlugin : public flutter::Plugin {
 public:
  KinaiyaDeviceCredentialPlugin(flutter::BinaryMessenger* messenger,
                                std::shared_ptr<PlatformDispatcher> dispatcher)
      : dispatcher_(std::move(dispatcher)), worker_(8) {
    channel_ = std::make_unique<flutter::MethodChannel<EncodableValue>>(
        messenger, "dev.kinaiya/device_credential_v1",
        &flutter::StandardMethodCodec::GetInstance());
    channel_->SetMethodCallHandler(
        [this](const flutter::MethodCall<EncodableValue>& call,
               MethodResultPtr result) { OnMethodCall(call, std::move(result)); });
  }

 private:
  void OnMethodCall(const flutter::MethodCall<EncodableValue>& call,
                    MethodResultPtr result) {
    const std::string& method = call.method_name();
    auto shared_res =
        std::shared_ptr<flutter::MethodResult<EncodableValue>>(std::move(result));
    auto weak_disp = std::weak_ptr<PlatformDispatcher>(dispatcher_);
    auto alive = dispatcher_->AliveToken();

    if (method == "read") {
      bool submitted = worker_.Submit([weak_disp, shared_res, alive]() {
        kinaiya::win::KinaiyaDeviceCredentialStore store;
        auto res = store.Read();
        if (auto disp = weak_disp.lock()) {
          disp->Post([shared_res, alive, res]() {
            if (!alive->load()) return;
            if (!res.ok) {
              shared_res->Error("credential_unavailable",
                                "Secure storage is unavailable.");
              return;
            }
            if (!res.value.has_value()) {
              shared_res->Success(EncodableValue());
              return;
            }
            shared_res->Success(EncodableValue(*res.value));
          });
        }
      });
      if (!submitted) {
        shared_res->Error("credential_unavailable",
                          "Secure storage is unavailable.");
      }
      return;
    }

    if (method == "write") {
      const auto* val =
          call.arguments() ? std::get_if<std::string>(call.arguments()) : nullptr;
      if (val == nullptr) {
        shared_res->Error("credential_unavailable",
                          "Secure storage is unavailable.");
        return;
      }
      std::string copy = *val;
      bool submitted =
          worker_.Submit([weak_disp, shared_res, alive, copy = std::move(copy)]() {
            kinaiya::win::KinaiyaDeviceCredentialStore store;
            bool ok = store.Write(copy);
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, ok]() {
                if (!alive->load()) return;
                if (!ok) {
                  shared_res->Error("credential_unavailable",
                                    "Secure storage is unavailable.");
                  return;
                }
                shared_res->Success(EncodableValue());
              });
            }
          });
      if (!submitted) {
        shared_res->Error("credential_unavailable",
                          "Secure storage is unavailable.");
      }
      return;
    }

    if (method == "clear") {
      bool submitted = worker_.Submit([weak_disp, shared_res, alive]() {
        kinaiya::win::KinaiyaDeviceCredentialStore store;
        bool ok = store.Clear();
        if (auto disp = weak_disp.lock()) {
          disp->Post([shared_res, alive, ok]() {
            if (!alive->load()) return;
            if (!ok) {
              shared_res->Error("credential_unavailable",
                                "Secure storage is unavailable.");
              return;
            }
            shared_res->Success(EncodableValue());
          });
        }
      });
      if (!submitted) {
        shared_res->Error("credential_unavailable",
                          "Secure storage is unavailable.");
      }
      return;
    }

    shared_res->NotImplemented();
  }

  std::shared_ptr<PlatformDispatcher> dispatcher_;
  SerialWorker worker_;
  std::unique_ptr<flutter::MethodChannel<EncodableValue>> channel_;
};

// 2. KinaiyaPresentationStoragePlugin
class KinaiyaPresentationStoragePlugin : public flutter::Plugin {
 public:
  KinaiyaPresentationStoragePlugin(
      flutter::BinaryMessenger* messenger,
      std::shared_ptr<PlatformDispatcher> dispatcher)
      : dispatcher_(std::move(dispatcher)), worker_(2) {
    channel_ = std::make_unique<flutter::MethodChannel<EncodableValue>>(
        messenger, "dev.kinaiya/presentation_storage_v1",
        &flutter::StandardMethodCodec::GetInstance());
    channel_->SetMethodCallHandler(
        [this](const flutter::MethodCall<EncodableValue>& call,
               MethodResultPtr result) { OnMethodCall(call, std::move(result)); });
  }

 private:
  void OnMethodCall(const flutter::MethodCall<EncodableValue>& call,
                    MethodResultPtr result) {
    const std::string& method = call.method_name();
    auto shared_res =
        std::shared_ptr<flutter::MethodResult<EncodableValue>>(std::move(result));
    auto weak_disp = std::weak_ptr<PlatformDispatcher>(dispatcher_);
    auto alive = dispatcher_->AliveToken();

    if (method == "read") {
      bool submitted = worker_.Submit([weak_disp, shared_res, alive]() {
        kinaiya::win::KinaiyaPresentationStore store;
        auto res = store.Read();
        if (auto disp = weak_disp.lock()) {
          disp->Post([shared_res, alive, res]() {
            if (!alive->load()) return;
            switch (res.status) {
              case kinaiya::win::PresentationStatus::kOk:
                shared_res->Success(res.snapshot.has_value()
                                        ? EncodableValue(*res.snapshot)
                                        : EncodableValue());
                break;
              case kinaiya::win::PresentationStatus::kInvalid:
                shared_res->Error("presentation_invalid",
                                  "Invalid presentation snapshot.");
                break;
              case kinaiya::win::PresentationStatus::kUnavailable:
                shared_res->Error("presentation_unavailable",
                                  "Presentation storage is unavailable.");
                break;
            }
          });
        }
      });
      if (!submitted) {
        shared_res->Error("presentation_busy", "Presentation storage is busy.");
      }
      return;
    }

    if (method == "write") {
      const auto* map =
          call.arguments() ? std::get_if<EncodableMap>(call.arguments()) : nullptr;
      auto snapshot = map ? GetStringField(*map, "snapshot") : std::nullopt;
      if (!snapshot.has_value()) {
        shared_res->Error("presentation_invalid",
                          "Invalid presentation snapshot.");
        return;
      }
      std::string copy = std::move(*snapshot);
      bool submitted =
          worker_.Submit([weak_disp, shared_res, alive, copy = std::move(copy)]() {
            kinaiya::win::KinaiyaPresentationStore store;
            auto st = store.Write(copy);
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, st]() {
                if (!alive->load()) return;
                switch (st) {
                  case kinaiya::win::PresentationStatus::kOk:
                    shared_res->Success(EncodableValue());
                    break;
                  case kinaiya::win::PresentationStatus::kInvalid:
                    shared_res->Error("presentation_invalid",
                                      "Invalid presentation snapshot.");
                    break;
                  case kinaiya::win::PresentationStatus::kUnavailable:
                    shared_res->Error("presentation_unavailable",
                                      "Presentation storage is unavailable.");
                    break;
                }
              });
            }
          });
      if (!submitted) {
        shared_res->Error("presentation_busy", "Presentation storage is busy.");
      }
      return;
    }

    shared_res->NotImplemented();
  }

  std::shared_ptr<PlatformDispatcher> dispatcher_;
  SerialWorker worker_;
  std::unique_ptr<flutter::MethodChannel<EncodableValue>> channel_;
};

// 3. KinaiyaDistributionPlugin
class KinaiyaDistributionPlugin : public flutter::Plugin {
 public:
  explicit KinaiyaDistributionPlugin(flutter::BinaryMessenger* messenger) {
    channel_ = std::make_unique<flutter::MethodChannel<EncodableValue>>(
        messenger, "kinaiya/distribution",
        &flutter::StandardMethodCodec::GetInstance());
    channel_->SetMethodCallHandler(
        [](const flutter::MethodCall<EncodableValue>& call,
           MethodResultPtr result) {
          if (call.method_name() != "openReleasePage") {
            result->NotImplemented();
            return;
          }
          const auto* url = call.arguments()
                                ? std::get_if<std::string>(call.arguments())
                                : nullptr;
          if (url == nullptr) {
            result->Success(EncodableValue(false));
            return;
          }
          result->Success(
              EncodableValue(kinaiya::win::OpenOfficialReleaseUrl(*url)));
        });
  }

 private:
  std::unique_ptr<flutter::MethodChannel<EncodableValue>> channel_;
};

// 4. KinaiyaWasapiAudioPlugin
class KinaiyaWasapiAudioPlugin : public flutter::Plugin {
 public:
  KinaiyaWasapiAudioPlugin(flutter::BinaryMessenger* messenger,
                           std::shared_ptr<PlatformDispatcher> dispatcher)
      : dispatcher_(std::move(dispatcher)) {
    channel_ = std::make_unique<flutter::MethodChannel<EncodableValue>>(
        messenger, "dev.kinaiya/speech_audio_v1",
        &flutter::StandardMethodCodec::GetInstance());
    channel_->SetMethodCallHandler(
        [this](const flutter::MethodCall<EncodableValue>& call,
               MethodResultPtr result) { OnMethodCall(call, std::move(result)); });
  }

 private:
  void OnMethodCall(const flutter::MethodCall<EncodableValue>& call,
                    MethodResultPtr result) {
    const std::string& method = call.method_name();
    const auto* args_map =
        call.arguments() ? std::get_if<EncodableMap>(call.arguments()) : nullptr;

    if (method == "capabilities") {
      EncodableMap caps;
      caps[EncodableValue("mic")] = EncodableValue(engine_.AvailableMic());
      caps[EncodableValue("playback")] =
          EncodableValue(engine_.AvailablePlayback());
      result->Success(EncodableValue(std::move(caps)));
      return;
    }

    if (method == "audioInputs") {
      std::vector<kinaiya::audio::AudioEndpointInfo> list;
      if (!engine_.ListAudioInputs(list)) {
        result->Error("unavailable", "Audio input selection unavailable");
        return;
      }
      result->Success(EncodableValue(EncodeEndpointList(list)));
      return;
    }

    if (method == "selectAudioInput") {
      auto id = args_map ? GetStringField(*args_map, "id") : std::nullopt;
      if (!id.has_value()) {
        result->Success(EncodableValue("invalid"));
        return;
      }
      result->Success(EncodableValue(engine_.SelectAudioInput(*id)));
      return;
    }

    if (method == "useDefaultAudioInput") {
      result->Success(EncodableValue(engine_.UseDefaultAudioInput()));
      return;
    }

    if (method == "audioOutputs") {
      std::vector<kinaiya::audio::AudioEndpointInfo> list;
      if (!engine_.ListAudioOutputs(list)) {
        result->Error("unavailable", "Audio output selection unavailable");
        return;
      }
      result->Success(EncodableValue(EncodeEndpointList(list)));
      return;
    }

    if (method == "selectAudioOutput") {
      auto id = args_map ? GetStringField(*args_map, "id") : std::nullopt;
      if (!id.has_value()) {
        result->Success(EncodableValue("invalid"));
        return;
      }
      result->Success(EncodableValue(engine_.SelectAudioOutput(*id)));
      return;
    }

    if (method == "useDefaultAudioOutput") {
      result->Success(EncodableValue(engine_.UseDefaultAudioOutput()));
      return;
    }

    if (method == "startArmed") {
      result->Success(EncodableValue(engine_.StartArmed()));
      return;
    }

    if (method == "stopArmed") {
      engine_.StopArmed();
      result->Success(EncodableValue());
      return;
    }

    if (method == "beginClip") {
      result->Success(EncodableValue(engine_.BeginClip()));
      return;
    }

    if (method == "finishClip" || method == "stopRecording") {
      auto outcome = (method == "finishClip") ? engine_.FinishClip()
                                              : engine_.StopRecording();
      if (outcome.overflow) {
        EncodableMap err;
        err[EncodableValue("native_error")] = EncodableValue("overflow");
        result->Success(EncodableValue(std::move(err)));
        return;
      }
      if (outcome.unavailable) {
        EncodableMap err;
        err[EncodableValue("native_error")] = EncodableValue("unavailable");
        result->Success(EncodableValue(std::move(err)));
        return;
      }
      if (outcome.wav_bytes.empty()) {
        result->Success(EncodableValue());
        return;
      }
      EncodableMap res;
      res[EncodableValue("mime")] = EncodableValue("audio/wav");
      res[EncodableValue("filename")] = EncodableValue("recording.wav");
      res[EncodableValue("bytes")] = EncodableValue(outcome.wav_bytes);
      result->Success(EncodableValue(std::move(res)));
      return;
    }

    if (method == "captureEpoch") {
      result->Success(EncodableValue(engine_.CaptureEpoch()));
      return;
    }

    if (method == "startRecording") {
      result->Success(EncodableValue(engine_.StartRecording()));
      return;
    }

    if (method == "cancelRecording") {
      engine_.CancelRecording();
      result->Success(EncodableValue());
      return;
    }

    if (method == "configureNativePcmCapture") {
      auto enabled =
          args_map ? GetBoolField(*args_map, "enabled") : std::nullopt;
      if (!enabled.has_value()) {
        result->Success(EncodableValue(false));
        return;
      }
      result->Success(
          EncodableValue(engine_.ConfigureNativePcmCapture(*enabled)));
      return;
    }

    if (method == "configureIncrementalPcmCapture") {
      auto enabled =
          args_map ? GetBoolField(*args_map, "enabled") : std::nullopt;
      if (!enabled.has_value()) {
        result->Success(EncodableValue(false));
        return;
      }
      result->Success(
          EncodableValue(engine_.ConfigureIncrementalPcmCapture(*enabled)));
      return;
    }

    if (method == "incrementalPcmState") {
      result->Success(
          EncodableValue(EncodeIncrementalState(engine_.IncrementalPcmState())));
      return;
    }

    if (method == "peekIncrementalPcm") {
      auto pkt = engine_.PeekIncrementalPcm();
      if (!pkt.has_value()) {
        result->Success(EncodableValue());
        return;
      }
      EncodableMap m;
      m[EncodableValue("capture_epoch")] = EncodableValue(pkt->capture_epoch);
      m[EncodableValue("sequence")] = EncodableValue(pkt->sequence);
      m[EncodableValue("sample_offset")] = EncodableValue(pkt->sample_offset);
      m[EncodableValue("sample_count")] = EncodableValue(pkt->sample_count);
      m[EncodableValue("sample_rate")] = EncodableValue(pkt->sample_rate);
      m[EncodableValue("user_speaking")] = EncodableValue(pkt->user_speaking);
      m[EncodableValue("pcm16_base64")] = EncodableValue(pkt->pcm16_base64);
      result->Success(EncodableValue(std::move(m)));
      return;
    }

    if (method == "waitIncrementalPcm") {
      auto epoch =
          args_map ? GetInt64Field(*args_map, "capture_epoch") : std::nullopt;
      if (!epoch.has_value()) {
        result->Error("invalid", "Invalid incremental capture identity");
        return;
      }
      auto shared_res = std::shared_ptr<flutter::MethodResult<EncodableValue>>(
          std::move(result));
      auto weak_disp = std::weak_ptr<PlatformDispatcher>(dispatcher_);
      auto alive = dispatcher_->AliveToken();
      engine_.WaitIncrementalPcmAsync(
          *epoch, [weak_disp, shared_res, alive](
                      const kinaiya::audio::IncrementalPcmStateSnapshot& snap) {
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, snap]() {
                if (!alive->load()) return;
                shared_res->Success(
                    EncodableValue(EncodeIncrementalState(snap)));
              });
            }
          });
      return;
    }

    if (method == "acknowledgeIncrementalPcm") {
      auto epoch =
          args_map ? GetInt64Field(*args_map, "capture_epoch") : std::nullopt;
      auto seq = args_map ? GetInt64Field(*args_map, "sequence") : std::nullopt;
      auto offset =
          args_map ? GetInt64Field(*args_map, "sample_offset") : std::nullopt;
      auto count =
          args_map ? GetInt64Field(*args_map, "sample_count") : std::nullopt;
      if (!epoch.has_value() || !seq.has_value() || !offset.has_value() ||
          !count.has_value()) {
        result->Success(EncodableValue(false));
        return;
      }
      result->Success(EncodableValue(
          engine_.AcknowledgeIncrementalPcm(*epoch, *seq, *offset, *count)));
      return;
    }

    if (method == "rotateIncrementalPcm") {
      auto epoch =
          args_map ? GetInt64Field(*args_map, "capture_epoch") : std::nullopt;
      auto next_seq =
          args_map ? GetInt64Field(*args_map, "next_sequence") : std::nullopt;
      auto offset =
          args_map ? GetInt64Field(*args_map, "sample_offset") : std::nullopt;
      if (!epoch.has_value() || !next_seq.has_value() || !offset.has_value()) {
        result->Error("unavailable", "Incremental rollover unavailable");
        return;
      }
      kinaiya::audio::IncrementalPcmBoundaryData expected{
          *epoch, *next_seq, *offset};
      auto rot = engine_.RotateIncrementalPcm(expected);
      if (!rot.has_value()) {
        result->Error("unavailable", "Incremental rollover unavailable");
        return;
      }
      EncodableMap orig;
      orig[EncodableValue("capture_epoch")] =
          EncodableValue(rot->original.capture_epoch);
      orig[EncodableValue("next_sequence")] =
          EncodableValue(rot->original.next_sequence);
      orig[EncodableValue("sample_offset")] =
          EncodableValue(rot->original.sample_offset);
      EncodableMap out;
      out[EncodableValue("schema_version")] =
          EncodableValue(rot->schema_version);
      out[EncodableValue("protocol")] = EncodableValue(rot->protocol);
      out[EncodableValue("original")] = EncodableValue(std::move(orig));
      out[EncodableValue("capture_epoch")] = EncodableValue(rot->capture_epoch);
      result->Success(EncodableValue(std::move(out)));
      return;
    }

    if (method == "releaseIncrementalPcm") {
      auto epoch =
          args_map ? GetInt64Field(*args_map, "capture_epoch") : std::nullopt;
      if (!epoch.has_value()) {
        result->Success(EncodableValue(false));
        return;
      }
      result->Success(EncodableValue(engine_.ReleaseIncrementalPcm(*epoch)));
      return;
    }

    if (method == "incrementalUserSpeaking") {
      auto epoch =
          args_map ? GetInt64Field(*args_map, "capture_epoch") : std::nullopt;
      if (!epoch.has_value()) {
        result->Error("unavailable", "Speaking observation unavailable");
        return;
      }
      auto speaking = engine_.IncrementalUserSpeaking(*epoch);
      if (!speaking.has_value()) {
        result->Error("unavailable", "Speaking observation unavailable");
        return;
      }
      result->Success(EncodableValue(*speaking));
      return;
    }

    if (method == "configureVad") {
      auto end_silence =
          args_map ? GetInt64Field(*args_map, "endSilenceMs") : std::nullopt;
      if (end_silence.has_value()) {
        engine_.ConfigureVadEndSilence(static_cast<int>(*end_silence));
      }
      result->Success(EncodableValue());
      return;
    }

    if (method == "configureVadSettings") {
      if (!args_map) {
        result->Error("invalid", "Invalid microphone settings");
        return;
      }
      kinaiya::audio::VadConfig cfg;
      auto adaptive = GetBoolField(*args_map, "adaptive");
      auto sensitivity = GetStringField(*args_map, "sensitivity");
      auto min_speech = GetInt64Field(*args_map, "minSpeechMs");
      auto barge = GetInt64Field(*args_map, "bargeMs");
      auto end_silence = GetInt64Field(*args_map, "endSilenceMs");
      if (!adaptive.has_value() || !sensitivity.has_value() ||
          !min_speech.has_value() || !barge.has_value() ||
          !end_silence.has_value()) {
        result->Error("invalid", "Invalid microphone settings");
        return;
      }
      cfg.adaptive = *adaptive;
      cfg.sensitivity = *sensitivity;
      cfg.min_speech_ms = static_cast<int>(*min_speech);
      cfg.barge_ms = static_cast<int>(*barge);
      cfg.end_silence_ms = static_cast<int>(*end_silence);
      kinaiya::audio::VadConfig applied;
      if (!engine_.ConfigureVadSettings(cfg, applied)) {
        result->Error("invalid", "Invalid microphone settings");
        return;
      }
      EncodableMap out;
      out[EncodableValue("schemaVersion")] = EncodableValue(1);
      out[EncodableValue("adaptive")] = EncodableValue(applied.adaptive);
      out[EncodableValue("sensitivity")] = EncodableValue(applied.sensitivity);
      out[EncodableValue("minSpeechMs")] =
          EncodableValue(static_cast<int64_t>(applied.min_speech_ms));
      out[EncodableValue("bargeMs")] =
          EncodableValue(static_cast<int64_t>(applied.barge_ms));
      out[EncodableValue("endSilenceMs")] =
          EncodableValue(static_cast<int64_t>(applied.end_silence_ms));
      result->Success(EncodableValue(std::move(out)));
      return;
    }

    if (method == "recalibrateVad") {
      if (!engine_.RecalibrateVad()) {
        result->Error("unavailable", "Noise calibration unavailable");
        return;
      }
      result->Success(EncodableValue());
      return;
    }

    if (method == "queuePcm") {
      auto b64 = args_map ? GetStringField(*args_map, "base64") : std::nullopt;
      auto rate =
          args_map ? GetInt64Field(*args_map, "sampleRate") : std::nullopt;
      if (!b64.has_value() || !rate.has_value()) {
        result->Success(EncodableValue(false));
        return;
      }
      result->Success(
          EncodableValue(engine_.QueuePcm(*b64, static_cast<int>(*rate))));
      return;
    }

    if (method == "awaitPlayback") {
      auto shared_res = std::shared_ptr<flutter::MethodResult<EncodableValue>>(
          std::move(result));
      auto weak_disp = std::weak_ptr<PlatformDispatcher>(dispatcher_);
      auto alive = dispatcher_->AliveToken();
      engine_.AwaitPlaybackAsync(
          [weak_disp, shared_res, alive](const std::string& status) {
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, status]() {
                if (!alive->load()) return;
                shared_res->Success(EncodableValue(status));
              });
            }
          });
      return;
    }

    if (method == "stopPlayback") {
      engine_.StopPlayback();
      result->Success(EncodableValue());
      return;
    }

    if (method == "isPlaying") {
      result->Success(EncodableValue(engine_.IsPlaying()));
      return;
    }

    if (method == "mouthFrame") {
      auto f = engine_.GetMouthFrame();
      EncodableMap m;
      m[EncodableValue("openness")] = EncodableValue(f.openness);
      m[EncodableValue("viseme")] =
          f.viseme.empty() ? EncodableValue() : EncodableValue(f.viseme);
      m[EncodableValue("active")] = EncodableValue(f.active);
      result->Success(EncodableValue(std::move(m)));
      return;
    }

    if (method == "playbackFrame") {
      auto f = engine_.GetPlaybackFrame();
      EncodableMap m;
      m[EncodableValue("rms")] = EncodableValue(f.rms);
      m[EncodableValue("active")] = EncodableValue(f.active);
      result->Success(EncodableValue(std::move(m)));
      return;
    }

    if (method == "pollBridgeEvents") {
      auto events = engine_.PollBridgeEvents();
      EncodableList out;
      for (const auto& ev : events) {
        EncodableMap m;
        m[EncodableValue("type")] = EncodableValue(ev.type);
        if (ev.epoch.has_value()) {
          m[EncodableValue("epoch")] = EncodableValue(*ev.epoch);
        }
        if (ev.active.has_value()) {
          m[EncodableValue("active")] = EncodableValue(*ev.active);
        }
        if (ev.status.has_value()) {
          m[EncodableValue("status")] = EncodableValue(*ev.status);
        }
        if (ev.reason.has_value()) {
          m[EncodableValue("reason")] = EncodableValue(*ev.reason);
        }
        out.push_back(EncodableValue(std::move(m)));
      }
      result->Success(EncodableValue(std::move(out)));
      return;
    }

    if (method == "dispose") {
      engine_.Dispose();
      result->Success(EncodableValue());
      return;
    }

    result->NotImplemented();
  }

  std::shared_ptr<PlatformDispatcher> dispatcher_;
  kinaiya::audio::KinaiyaWasapiAudioEngine engine_;
  std::unique_ptr<flutter::MethodChannel<EncodableValue>> channel_;
};

// 5. KinaiyaHostBridgePlugin
class KinaiyaHostBridgePlugin : public flutter::Plugin {
 public:
  KinaiyaHostBridgePlugin(flutter::BinaryMessenger* messenger,
                          std::shared_ptr<PlatformDispatcher> dispatcher)
      : dispatcher_(std::move(dispatcher)),
        worker_(4),
        bridge_(std::make_shared<kinaiya::win::KinaiyaHostBridge>()) {
    channel_ = std::make_unique<flutter::MethodChannel<EncodableValue>>(
        messenger, "dev.kinaiya/host_bridge_v1",
        &flutter::StandardMethodCodec::GetInstance());
    channel_->SetMethodCallHandler(
        [this](const flutter::MethodCall<EncodableValue>& call,
               MethodResultPtr result) {
          OnMethodCall(call, std::move(result));
        });
  }

 private:
  static EncodableMap EncodeInspection(
      const kinaiya::win::InstallationInspection& insp) {
    EncodableMap out;
    out[EncodableValue("installed")] = EncodableValue(insp.installed);
    out[EncodableValue("configured")] = EncodableValue(insp.configured);
    out[EncodableValue("install_root")] =
        insp.install_root.has_value() ? EncodableValue(*insp.install_root)
                                      : EncodableValue();

    EncodableMap layout_map;
    for (const auto& kv : insp.layout) {
      layout_map[EncodableValue(kv.first)] = EncodableValue(kv.second);
    }
    out[EncodableValue("layout")] = EncodableValue(std::move(layout_map));
    out[EncodableValue("generation")] =
        insp.generation.has_value() ? EncodableValue(*insp.generation)
                                    : EncodableValue();

    EncodableMap topo;
    topo[EncodableValue("agent")] = EncodableValue(insp.topology.agent);
    topo[EncodableValue("converse")] = EncodableValue(insp.topology.converse);
    topo[EncodableValue("decisions")] =
        EncodableValue(insp.topology.decisions);
    topo[EncodableValue("mode")] = EncodableValue(insp.topology.mode);
    out[EncodableValue("topology")] = EncodableValue(std::move(topo));

    EncodableMap ports;
    ports[EncodableValue("session")] =
        EncodableValue(static_cast<int32_t>(insp.ports.session));
    if (insp.ports.agent.has_value()) {
      ports[EncodableValue("agent")] =
          EncodableValue(static_cast<int32_t>(*insp.ports.agent));
    }
    if (insp.ports.converse.has_value()) {
      ports[EncodableValue("converse")] =
          EncodableValue(static_cast<int32_t>(*insp.ports.converse));
    }
    if (insp.ports.decisions.has_value()) {
      ports[EncodableValue("decisions")] =
          EncodableValue(static_cast<int32_t>(*insp.ports.decisions));
    }
    out[EncodableValue("ports")] = EncodableValue(std::move(ports));

    out[EncodableValue("workspace")] =
        insp.workspace.has_value() ? EncodableValue(*insp.workspace)
                                   : EncodableValue();

    EncodableMap providers;
    for (const auto& kv : insp.providers) {
      EncodableMap p;
      p[EncodableValue("kind")] = EncodableValue(kv.second.kind);
      p[EncodableValue("base_url")] = EncodableValue(kv.second.base_url);
      p[EncodableValue("model")] = EncodableValue(kv.second.model);
      p[EncodableValue("allow_cloud")] = EncodableValue(kv.second.allow_cloud);
      if (kv.second.credential_env.has_value()) {
        p[EncodableValue("credential_env")] =
            EncodableValue(*kv.second.credential_env);
      }
      providers[EncodableValue(kv.first)] = EncodableValue(std::move(p));
    }
    out[EncodableValue("providers")] = EncodableValue(std::move(providers));
    out[EncodableValue("onboarding_completed")] =
        EncodableValue(insp.onboarding_completed);
    return out;
  }

  void OnMethodCall(const flutter::MethodCall<EncodableValue>& call,
                    MethodResultPtr result) {
    const std::string& method = call.method_name();
    const auto* args_map =
        call.arguments() ? std::get_if<EncodableMap>(call.arguments()) : nullptr;
    auto shared_res =
        std::shared_ptr<flutter::MethodResult<EncodableValue>>(std::move(result));
    auto weak_disp = std::weak_ptr<PlatformDispatcher>(dispatcher_);
    auto alive = dispatcher_->AliveToken();
    auto bridge = bridge_;

    if (method == "inspectInstallation") {
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge]() {
            auto insp = bridge->InspectInstallation();
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, insp = std::move(insp)]() {
                if (!alive->load()) return;
                if (!insp.ok && !insp.error.code.empty()) {
                  shared_res->Error(insp.error.code, insp.error.message);
                  return;
                }
                shared_res->Success(EncodableValue(EncodeInspection(insp)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    if (method == "localHostStatus") {
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge]() {
            auto st = bridge->GetLocalHostStatus();
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, st = std::move(st)]() {
                if (!alive->load()) return;
                EncodableMap m;
                m[EncodableValue("running")] = EncodableValue(st.running);
                m[EncodableValue("owned_by_desktop")] =
                    EncodableValue(st.owned_by_desktop);
                m[EncodableValue("external_owner")] =
                    EncodableValue(st.external_owner);
                EncodableMap pr;
                for (const auto& kv : st.ports_ready) {
                  pr[EncodableValue(kv.first)] = EncodableValue(kv.second);
                }
                m[EncodableValue("ports_ready")] = EncodableValue(std::move(pr));
                m[EncodableValue("last_error")] =
                    st.last_error.has_value() ? EncodableValue(*st.last_error)
                                              : EncodableValue();
                shared_res->Success(EncodableValue(std::move(m)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    if (method == "startLocalHost") {
      int timeout_ms = 15000;
      if (args_map != nullptr) {
        if (auto t = GetInt64Field(*args_map, "timeout_ms")) {
          timeout_ms = static_cast<int>(*t);
        }
      }
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge, timeout_ms]() {
            auto res = bridge->StartLocalHost(timeout_ms);
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, res = std::move(res)]() {
                if (!alive->load()) return;
                if (!res.ok) {
                  shared_res->Error(res.error.code.empty()
                                        ? "host_start_failed"
                                        : res.error.code,
                                    res.error.message);
                  return;
                }
                EncodableMap m;
                m[EncodableValue("running")] = EncodableValue(res.running);
                m[EncodableValue("owned_by_desktop")] =
                    EncodableValue(res.owned_by_desktop);
                m[EncodableValue("external_owner")] =
                    EncodableValue(res.external_owner);
                EncodableMap ports;
                for (const auto& kv : res.ports) {
                  ports[EncodableValue(kv.first)] =
                      EncodableValue(static_cast<int32_t>(kv.second));
                }
                m[EncodableValue("ports")] = EncodableValue(std::move(ports));
                shared_res->Success(EncodableValue(std::move(m)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    if (method == "stopLocalHost") {
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge]() {
            bool stopped = bridge->StopLocalHost();
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, stopped]() {
                if (!alive->load()) return;
                EncodableMap m;
                m[EncodableValue("stopped")] = EncodableValue(stopped);
                shared_res->Success(EncodableValue(std::move(m)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    if (method == "pairLocalDesktop") {
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge]() {
            auto res = bridge->PairLocalDesktop();
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, res = std::move(res)]() {
                if (!alive->load()) return;
                if (!res.ok) {
                  shared_res->Error(
                      res.error.code.empty() ? "pairing_failed" : res.error.code,
                      res.error.message);
                  return;
                }
                EncodableMap m;
                m[EncodableValue("paired")] = EncodableValue(res.paired);
                m[EncodableValue("device_id")] = EncodableValue(res.device_id);
                m[EncodableValue("session_url")] =
                    EncodableValue(res.session_url);
                m[EncodableValue("agent_url")] = EncodableValue(res.agent_url);
                m[EncodableValue("converse_url")] =
                    EncodableValue(res.converse_url);
                m[EncodableValue("decisions_url")] =
                    res.decisions_url.has_value()
                        ? EncodableValue(*res.decisions_url)
                        : EncodableValue();
                shared_res->Success(EncodableValue(std::move(m)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    if (method == "issueOwnerPairingCode") {
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge]() {
            auto res = bridge->IssueOwnerPairingCode();
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, res = std::move(res)]() {
                if (!alive->load()) return;
                if (!res.ok) {
                  shared_res->Error(
                      res.error.code.empty() ? "pairing_failed" : res.error.code,
                      res.error.message);
                  return;
                }
                EncodableMap m;
                m[EncodableValue("pairing_code")] =
                    EncodableValue(res.pairing_code);
                m[EncodableValue("expires_at")] =
                    EncodableValue(res.expires_at);
                m[EncodableValue("session_url")] =
                    EncodableValue(res.session_url);
                shared_res->Success(EncodableValue(std::move(m)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    if (method == "completeOnboarding") {
      auto completed =
          args_map ? GetBoolField(*args_map, "completed") : std::nullopt;
      if (!completed.has_value()) {
        shared_res->Error("invalid_argument",
                          "completeOnboarding requires boolean 'completed'.");
        return;
      }
      bool val = *completed;
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge, val]() {
            auto res = bridge->CompleteOnboarding(val);
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, res = std::move(res)]() {
                if (!alive->load()) return;
                if (!res.ok) {
                  shared_res->Error(res.error.code, res.error.message);
                  return;
                }
                EncodableMap m;
                m[EncodableValue("completed")] = EncodableValue(res.completed);
                shared_res->Success(EncodableValue(std::move(m)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    if (method == "launchSetupWizard") {
      std::string mode = "wizard";
      std::string section;
      if (args_map != nullptr) {
        if (auto m = GetStringField(*args_map, "mode")) mode = *m;
        if (auto s = GetStringField(*args_map, "section")) section = *s;
      }
      if (!worker_.Submit([weak_disp, shared_res, alive, bridge, mode, section]() {
            auto res = bridge->LaunchSetupWizard(mode, section);
            if (auto disp = weak_disp.lock()) {
              disp->Post([shared_res, alive, res = std::move(res)]() {
                if (!alive->load()) return;
                if (!res.ok) {
                  shared_res->Error(res.error.code, res.error.message);
                  return;
                }
                EncodableMap m;
                m[EncodableValue("launched")] = EncodableValue(res.launched);
                shared_res->Success(EncodableValue(std::move(m)));
              });
            }
          })) {
        shared_res->Error("bridge_busy", "Host bridge worker is busy.");
      }
      return;
    }

    shared_res->NotImplemented();
  }

  std::shared_ptr<PlatformDispatcher> dispatcher_;
  SerialWorker worker_;
  std::shared_ptr<kinaiya::win::KinaiyaHostBridge> bridge_;
  std::unique_ptr<flutter::MethodChannel<EncodableValue>> channel_;
};

// Container plugin holding our PlatformDispatcher + 5 channel plugins together
// with deterministic destruction order (dispatcher & engine tear down cleanly).
class KinaiyaWindowsBundlePlugin : public flutter::Plugin {
 public:
  explicit KinaiyaWindowsBundlePlugin(flutter::BinaryMessenger* messenger)
      : dispatcher_(std::make_shared<PlatformDispatcher>()),
        credential_(messenger, dispatcher_),
        presentation_(messenger, dispatcher_),
        distribution_(messenger),
        audio_(messenger, dispatcher_),
        host_bridge_(messenger, dispatcher_) {}

 private:
  std::shared_ptr<PlatformDispatcher> dispatcher_;
  KinaiyaDeviceCredentialPlugin credential_;
  KinaiyaPresentationStoragePlugin presentation_;
  KinaiyaDistributionPlugin distribution_;
  KinaiyaWasapiAudioPlugin audio_;
  KinaiyaHostBridgePlugin host_bridge_;
};

}  // namespace

void RegisterKinaiyaPlugins(flutter::PluginRegistry* registry) {
  auto* registrar =
      flutter::PluginRegistrarManager::GetInstance()
          ->GetRegistrar<flutter::PluginRegistrarWindows>(
              registry->GetRegistrarForPlugin("KinaiyaWindowsBundlePlugin"));
  if (registrar == nullptr) return;
  auto bundle =
      std::make_unique<KinaiyaWindowsBundlePlugin>(registrar->messenger());
  registrar->AddPlugin(std::move(bundle));
}

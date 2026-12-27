/// Native Windows WASAPI speech-audio implementation over `MethodChannel`.
///
/// On non-Windows `dart.library.io` platforms (Android, iOS, Linux, macOS),
/// [createSpeechAudio] returns the honest unavailable stub.
library;

import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

import 'speech_audio.dart';
import 'speech_audio_stub.dart' as stub;

const _speechAudioChannelName = 'dev.kinaiya/speech_audio_v1';

Map<String, Object?>? _asStringMap(Object? value) {
  if (value is! Map) return null;
  final out = <String, Object?>{};
  for (final entry in value.entries) {
    final key = entry.key;
    if (key is! String) return null;
    final v = entry.value;
    if (v is Map) {
      final nested = _asStringMap(v);
      if (nested == null) return null;
      out[key] = nested;
    } else {
      out[key] = v;
    }
  }
  return out;
}

class WindowsSpeechAudio
    implements
        SpeechAudio,
        SpeechMouthAudio,
        SpeechPlaybackAudio,
        AdaptiveVadAudio,
        NativePcmCaptureAudio,
        SegmentedPcmCaptureAudio,
        IncrementalSpeakingAudio,
        AudioInputSelection,
        AudioOutputSelection {
  WindowsSpeechAudio({
    MethodChannel channel = const MethodChannel(_speechAudioChannelName),
  }) : _channel = channel;

  final MethodChannel _channel;
  bool _nativePcmEnabled = false;

  void _checkEpoch(int epoch) {
    if (epoch < 1 || epoch > maxIncrementalPcmEpoch) {
      throw const FormatException('Invalid incremental capture identity');
    }
  }

  @override
  Future<bool> get availableMic async {
    try {
      final raw = await _channel.invokeMethod<Object?>('capabilities');
      final caps = _asStringMap(raw);
      return caps?['mic'] == true;
    } on PlatformException {
      return false;
    } on MissingPluginException {
      return false;
    }
  }

  @override
  Future<bool> get availablePlayback async {
    try {
      final raw = await _channel.invokeMethod<Object?>('capabilities');
      final caps = _asStringMap(raw);
      return caps?['playback'] == true;
    } on PlatformException {
      return false;
    } on MissingPluginException {
      return false;
    }
  }

  @override
  Future<String> startRecording() async {
    try {
      return await _channel.invokeMethod<String>('startRecording') ??
          'unavailable';
    } on PlatformException {
      return 'unavailable';
    } on MissingPluginException {
      return 'unavailable';
    }
  }

  @override
  Future<RecordedAudio?> chooseRecording() async => null;

  @override
  Future<RecordedAudio?> stopRecording() async {
    try {
      final raw = _asStringMap(
        await _channel.invokeMethod<Object?>('stopRecording'),
      );
      if (raw == null) return null;
      final bytes = raw['bytes'];
      if (bytes is! List<int> || bytes.isEmpty) return null;
      final mime = raw['mime'] is String
          ? raw['mime']! as String
          : 'audio/wav';
      final filename = raw['filename'] is String
          ? raw['filename']! as String
          : 'recording.wav';
      return RecordedAudio(
        mime,
        List<int>.unmodifiable(bytes),
        filename: filename,
      );
    } on PlatformException {
      return null;
    } on MissingPluginException {
      return null;
    }
  }

  @override
  Future<void> cancelRecording() async {
    try {
      await _channel.invokeMethod<void>('cancelRecording');
    } on PlatformException {
      // Best-effort cleanup.
    } on MissingPluginException {
      // Unavailable host.
    }
  }

  @override
  Future<bool> queuePcm(String base64, int sampleRate) async {
    try {
      final queued = await _channel.invokeMethod<bool>(
        'queuePcm',
        <String, Object?>{'base64': base64, 'sampleRate': sampleRate},
      );
      return queued ?? false;
    } on PlatformException {
      return false;
    } on MissingPluginException {
      return false;
    }
  }

  @override
  Future<bool> queuePcmWithVisemes(
    String base64,
    int sampleRate,
    Object? cues,
  ) => queuePcm(base64, sampleRate);

  @override
  Future<SpeechMouthFrame> mouthFrame() async {
    try {
      final raw = _asStringMap(
        await _channel.invokeMethod<Object?>('mouthFrame'),
      );
      return SpeechMouthFrame.fromJson(raw);
    } on PlatformException {
      return SpeechMouthFrame.closed;
    } on MissingPluginException {
      return SpeechMouthFrame.closed;
    }
  }

  @override
  Future<SpeechPlaybackFrame> playbackFrame() async {
    try {
      final raw = _asStringMap(
        await _channel.invokeMethod<Object?>('playbackFrame'),
      );
      return SpeechPlaybackFrame.fromJson(raw);
    } on PlatformException {
      return SpeechPlaybackFrame.quiet;
    } on MissingPluginException {
      return SpeechPlaybackFrame.quiet;
    }
  }

  @override
  Future<void> awaitPlayback() async {
    try {
      await _channel.invokeMethod<Object?>('awaitPlayback');
    } on PlatformException {
      // Render drain could not be observed.
    } on MissingPluginException {
      // Unavailable host.
    }
  }

  @override
  Future<void> stopPlayback() async {
    try {
      await _channel.invokeMethod<void>('stopPlayback');
    } on PlatformException {
      // Best-effort stop.
    } on MissingPluginException {
      // Unavailable host.
    }
  }

  @override
  Future<bool> get isPlaying async {
    try {
      return await _channel.invokeMethod<bool>('isPlaying') ?? false;
    } on PlatformException {
      return false;
    } on MissingPluginException {
      return false;
    }
  }

  @override
  Future<List<Map<String, Object?>>> pollBridgeEvents() async {
    try {
      final raw = await _channel.invokeMethod<Object?>('pollBridgeEvents');
      if (raw is! List) return const [];
      final out = <Map<String, Object?>>[];
      for (final item in raw) {
        final mapped = _asStringMap(item);
        if (mapped != null) out.add(mapped);
      }
      return out;
    } on PlatformException {
      return const [];
    } on MissingPluginException {
      return const [];
    }
  }

  @override
  Future<void> configureVad({required int endSilenceMs}) async {
    try {
      await _channel.invokeMethod<void>(
        'configureVad',
        <String, Object?>{'endSilenceMs': endSilenceMs},
      );
    } on PlatformException {
      // Ignore unavailable VAD configuration.
    } on MissingPluginException {
      // Unavailable host.
    }
  }

  @override
  bool get supportsVadSettings => true;

  @override
  Future<VadSettings> configureVadSettings(VadSettings settings) async {
    if (!settings.valid) {
      throw StateError('Microphone settings unavailable');
    }
    final raw = await _channel.invokeMethod<Object?>(
      'configureVadSettings',
      settings.toBridge(),
    );
    final applied = VadSettings.fromBridge(_asStringMap(raw));
    final expected = settings.toBridge();
    final actual = applied.toBridge();
    if (expected.length != actual.length ||
        expected.entries.any((e) => actual[e.key] != e.value)) {
      throw StateError('Microphone settings were not confirmed');
    }
    return applied;
  }

  @override
  Future<void> recalibrateVad() async {
    try {
      await _channel.invokeMethod<void>('recalibrateVad');
    } on PlatformException {
      throw StateError('Noise calibration unavailable');
    } on MissingPluginException {
      throw StateError('Noise calibration unavailable');
    }
  }

  @override
  Future<String> startArmed() async {
    try {
      return await _channel.invokeMethod<String>('startArmed') ?? 'unavailable';
    } on PlatformException {
      return 'unavailable';
    } on MissingPluginException {
      return 'unavailable';
    }
  }

  @override
  Future<void> stopArmed() async {
    try {
      await _channel.invokeMethod<void>('stopArmed');
    } on PlatformException {
      // Best-effort release.
    } on MissingPluginException {
      // Unavailable host.
    }
  }

  @override
  Future<String> beginClip() async {
    try {
      return await _channel.invokeMethod<String>('beginClip') ?? 'not-armed';
    } on PlatformException {
      return 'not-armed';
    } on MissingPluginException {
      return 'not-armed';
    }
  }

  @override
  Future<int> get captureEpoch async {
    try {
      return await _channel.invokeMethod<int>('captureEpoch') ?? 0;
    } on PlatformException {
      return 0;
    } on MissingPluginException {
      return 0;
    }
  }

  @override
  Future<RecordedAudio?> finishClip() async {
    final Object? rawObj;
    try {
      rawObj = await _channel.invokeMethod<Object?>('finishClip');
    } on PlatformException {
      return null;
    } on MissingPluginException {
      return null;
    }
    final raw = _asStringMap(rawObj);
    if (raw == null) return null;
    final err = raw['native_error'];
    if (err == 'overflow' || err == 'unavailable') {
      throw const FormatException('Native microphone capture unavailable');
    }
    final bytes = raw['bytes'];
    if (bytes is! List<int> || bytes.isEmpty) return null;
    final mime = raw['mime'] is String ? raw['mime']! as String : 'audio/wav';
    final filename = raw['filename'] is String
        ? raw['filename']! as String
        : 'recording.wav';
    return RecordedAudio(
      mime,
      _nativePcmEnabled
          ? List<int>.unmodifiable(bytes)
          : List<int>.from(bytes),
      filename: filename,
    );
  }

  @override
  bool get supportsNativePcmCapture => true;

  @override
  Future<void> configureNativePcmCapture(bool enabled) async {
    try {
      final ok = await _channel.invokeMethod<bool>(
        'configureNativePcmCapture',
        <String, Object?>{'enabled': enabled},
      );
      if (ok != true) {
        throw StateError('Native microphone capture unavailable');
      }
      _nativePcmEnabled = enabled;
    } on PlatformException {
      throw StateError('Native microphone capture unavailable');
    } on MissingPluginException {
      throw StateError('Native microphone capture unavailable');
    }
  }

  @override
  bool get supportsIncrementalPcmCapture => true;

  @override
  bool get supportsIncrementalPcmRollover => true;

  @override
  bool get supportsIncrementalSpeaking => true;

  @override
  Future<void> configureIncrementalPcmCapture(bool enabled) async {
    try {
      final ok = await _channel.invokeMethod<bool>(
        'configureIncrementalPcmCapture',
        <String, Object?>{'enabled': enabled},
      );
      if (ok != true) {
        throw StateError(
          'Incremental microphone configuration was not confirmed',
        );
      }
    } on PlatformException {
      throw StateError(
        'Incremental microphone configuration was not confirmed',
      );
    } on MissingPluginException {
      throw StateError(
        'Incremental microphone configuration was not confirmed',
      );
    }
  }

  @override
  Future<IncrementalPcmState> incrementalPcmState() async =>
      IncrementalPcmState.fromJson(
        _asStringMap(
          await _channel.invokeMethod<Object?>('incrementalPcmState'),
        ),
      );

  @override
  Future<IncrementalPcmPacket?> peekIncrementalPcm() async {
    final raw = await _channel.invokeMethod<Object?>('peekIncrementalPcm');
    if (raw == null) return null;
    return IncrementalPcmPacket.fromJson(_asStringMap(raw));
  }

  @override
  Future<IncrementalPcmState> waitIncrementalPcm(int captureEpoch) async {
    _checkEpoch(captureEpoch);
    final raw = await _channel.invokeMethod<Object?>(
      'waitIncrementalPcm',
      <String, Object?>{'capture_epoch': captureEpoch},
    );
    return IncrementalPcmState.fromJson(_asStringMap(raw));
  }

  @override
  Future<void> acknowledgeIncrementalPcm(IncrementalPcmPacket original) async {
    final ok = await _channel.invokeMethod<bool>(
      'acknowledgeIncrementalPcm',
      original.identity,
    );
    if (ok != true) {
      throw StateError(
        'Captured PCM acknowledgment did not match its original',
      );
    }
  }

  @override
  Future<void> releaseIncrementalPcm(int captureEpoch) async {
    _checkEpoch(captureEpoch);
    final ok = await _channel.invokeMethod<bool>(
      'releaseIncrementalPcm',
      <String, Object?>{'capture_epoch': captureEpoch},
    );
    if (ok != true) {
      throw StateError('Incremental capture retirement was not confirmed');
    }
  }

  @override
  Future<IncrementalPcmRotation> rotateIncrementalPcm(
    IncrementalPcmBoundary original,
  ) async {
    final raw = await _channel.invokeMethod<Object?>(
      'rotateIncrementalPcm',
      original.body,
    );
    return IncrementalPcmRotation.fromJson(_asStringMap(raw), original);
  }

  @override
  Future<bool> incrementalUserSpeaking(int captureEpoch) async {
    _checkEpoch(captureEpoch);
    try {
      final speaking = await _channel.invokeMethod<bool>(
        'incrementalUserSpeaking',
        <String, Object?>{'capture_epoch': captureEpoch},
      );
      if (speaking == null) {
        throw StateError(
          'Current incremental speaking observation is unavailable',
        );
      }
      return speaking;
    } on PlatformException {
      throw StateError(
        'Current incremental speaking observation is unavailable',
      );
    }
  }

  @override
  Future<List<AudioInputDevice>> audioInputs() async {
    try {
      final raw = _asStringMap(
        await _channel.invokeMethod<Object?>('audioInputs'),
      );
      if (raw == null || raw['supported'] != true || raw['devices'] is! List) {
        throw StateError('Audio input selection unavailable');
      }
      final devices = raw['devices']! as List;
      if (devices.length > 128) {
        throw StateError('Audio input selection unavailable');
      }
      final ids = <String>{};
      final result = <AudioInputDevice>[];
      for (final item in devices) {
        final d = _asStringMap(item);
        if (d == null ||
            d['id'] is! String ||
            (d['id']! as String).isEmpty ||
            (d['id']! as String).length > 4096 ||
            d['label'] is! String ||
            (d['label']! as String).length > 4096 ||
            d['selected'] is! bool ||
            !ids.add(d['id']! as String)) {
          throw StateError('Audio input selection unavailable');
        }
        result.add(
          AudioInputDevice(
            opaqueId: d['id']! as String,
            label: d['label']! as String,
            selected: d['selected']! as bool,
          ),
        );
      }
      return List<AudioInputDevice>.unmodifiable(result);
    } on AudioInputDiscoveryUnavailable {
      rethrow;
    } catch (_) {
      throw StateError('Audio input selection unavailable');
    }
  }

  @override
  Future<String> selectAudioInput(String opaqueId) async {
    if (opaqueId.isEmpty || opaqueId.length > 4096) return 'invalid';
    try {
      final status = await _channel.invokeMethod<String>(
        'selectAudioInput',
        <String, Object?>{'id': opaqueId},
      );
      return status ?? 'unavailable';
    } on PlatformException {
      return 'unavailable';
    } on MissingPluginException {
      return 'unavailable';
    }
  }

  @override
  Future<String> useDefaultAudioInput() async {
    try {
      return await _channel.invokeMethod<String>('useDefaultAudioInput') ??
          'unavailable';
    } on PlatformException {
      return 'unavailable';
    } on MissingPluginException {
      return 'unavailable';
    }
  }

  @override
  Future<List<AudioOutputDevice>> audioOutputs() async {
    try {
      final raw = _asStringMap(
        await _channel.invokeMethod<Object?>('audioOutputs'),
      );
      if (raw == null || raw['supported'] != true || raw['devices'] is! List) {
        throw StateError('Audio output selection unavailable');
      }
      final devices = raw['devices']! as List;
      if (devices.length > 128) {
        throw StateError('Audio output selection unavailable');
      }
      final ids = <String>{};
      final result = <AudioOutputDevice>[];
      for (final item in devices) {
        final d = _asStringMap(item);
        if (d == null ||
            d['id'] is! String ||
            (d['id']! as String).isEmpty ||
            (d['id']! as String).length > 4096 ||
            d['label'] is! String ||
            (d['label']! as String).length > 4096 ||
            d['selected'] is! bool ||
            !ids.add(d['id']! as String)) {
          throw StateError('Audio output selection unavailable');
        }
        result.add(
          AudioOutputDevice(
            opaqueId: d['id']! as String,
            label: d['label']! as String,
            selected: d['selected']! as bool,
          ),
        );
      }
      return List<AudioOutputDevice>.unmodifiable(result);
    } catch (_) {
      throw StateError('Audio output selection unavailable');
    }
  }

  @override
  Future<String> selectAudioOutput(String opaqueId) async {
    if (opaqueId.isEmpty || opaqueId.length > 4096) return 'invalid';
    try {
      final status = await _channel.invokeMethod<String>(
        'selectAudioOutput',
        <String, Object?>{'id': opaqueId},
      );
      return status ?? 'unavailable';
    } on PlatformException {
      return 'unavailable';
    } on MissingPluginException {
      return 'unavailable';
    }
  }

  @override
  Future<String> chooseAudioOutput() async => 'unavailable';

  @override
  Future<String> useDefaultAudioOutput() async {
    try {
      return await _channel.invokeMethod<String>('useDefaultAudioOutput') ??
          'unavailable';
    } on PlatformException {
      return 'unavailable';
    } on MissingPluginException {
      return 'unavailable';
    }
  }

  @override
  Future<void> dispose() async {
    try {
      await _channel.invokeMethod<void>('dispose');
    } on PlatformException {
      // Best-effort teardown.
    } on MissingPluginException {
      // Unavailable host.
    }
  }
}

@visibleForTesting
SpeechAudio createWindowsSpeechAudioForTest({
  MethodChannel channel = const MethodChannel(_speechAudioChannelName),
}) => WindowsSpeechAudio(channel: channel);

SpeechAudio createSpeechAudio() =>
    Platform.isWindows ? WindowsSpeechAudio() : stub.createSpeechAudio();

import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kinaiya_flutter/audio/incremental_pcm.dart';
import 'package:kinaiya_flutter/audio/speech_audio_windows.dart';
import 'package:kinaiya_flutter/config/device_pairing.dart';
import 'package:kinaiya_flutter/distribution/release_launcher.dart';
import 'package:kinaiya_flutter/presentation/storage.dart'
    as presentation_storage;
import 'package:kinaiya_flutter/presentation/storage_native.dart';

const _speechChannel = MethodChannel('dev.kinaiya/speech_audio_v1');
const _credChannel = MethodChannel('dev.kinaiya/device_credential_v1');
const _presChannel = MethodChannel('dev.kinaiya/presentation_storage_v1');
const _distChannel = MethodChannel('kinaiya/distribution');

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;

  tearDown(() {
    debugDefaultTargetPlatformOverride = null;
    messenger.setMockMethodCallHandler(_speechChannel, null);
    messenger.setMockMethodCallHandler(_credChannel, null);
    messenger.setMockMethodCallHandler(_presChannel, null);
    messenger.setMockMethodCallHandler(_distChannel, null);
  });

  group('createSpeechAudio platform selection', () {
    test(
      'returns WindowsSpeechAudio on Windows and stub elsewhere',
      () async {
        final created = createSpeechAudio();
        if (Platform.isWindows) {
          expect(created, isA<WindowsSpeechAudio>());
        } else {
          expect(created, isNot(isA<WindowsSpeechAudio>()));
          expect(await created.availableMic, isFalse);
          expect(await created.availablePlayback, isFalse);
        }
      },
    );
  });

  group('dev.kinaiya/speech_audio_v1 (WindowsSpeechAudio)', () {
    test(
      'capabilities, audioInputs/audioOutputs, and device selection',
      () async {
        debugDefaultTargetPlatformOverride = TargetPlatform.windows;
        final calls = <MethodCall>[];
        messenger.setMockMethodCallHandler(_speechChannel, (call) async {
          calls.add(call);
          return switch (call.method) {
            'capabilities' => <String, Object?>{'mic': true, 'playback': true},
            'audioInputs' => <String, Object?>{
              'supported': true,
              'devices': <Map<String, Object?>>[
                <String, Object?>{
                  'id': '{0.0.1.00000000}.{mic-1}',
                  'label': 'USB Mic',
                  'selected': true,
                },
              ],
            },
            'audioOutputs' => <String, Object?>{
              'supported': true,
              'devices': <Map<String, Object?>>[
                <String, Object?>{
                  'id': '{0.0.0.00000000}.{spk-1}',
                  'label': 'Desktop Speakers',
                  'selected': false,
                },
              ],
            },
            'selectAudioInput' => 'selected',
            'selectAudioOutput' => 'selected',
            'useDefaultAudioInput' => 'selected',
            'useDefaultAudioOutput' => 'selected',
            _ => null,
          };
        });

        final audio = createWindowsSpeechAudioForTest() as WindowsSpeechAudio;
        expect(await audio.availableMic, isTrue);
        expect(await audio.availablePlayback, isTrue);

        final inputs = await audio.audioInputs();
        expect(inputs, hasLength(1));
        expect(inputs.single.opaqueId, '{0.0.1.00000000}.{mic-1}');
        expect(inputs.single.label, 'USB Mic');
        expect(inputs.single.selected, isTrue);

        final outputs = await audio.audioOutputs();
        expect(outputs, hasLength(1));
        expect(outputs.single.opaqueId, '{0.0.0.00000000}.{spk-1}');
        expect(outputs.single.selected, isFalse);

        expect(
          await audio.selectAudioInput('{0.0.1.00000000}.{mic-1}'),
          'selected',
        );
        expect(
          await audio.selectAudioOutput('{0.0.0.00000000}.{spk-1}'),
          'selected',
        );
        expect(await audio.useDefaultAudioInput(), 'selected');
        expect(await audio.useDefaultAudioOutput(), 'selected');
        expect(
          calls.map((c) => c.method),
          containsAll(<String>[
            'capabilities',
            'audioInputs',
            'audioOutputs',
            'selectAudioInput',
            'selectAudioOutput',
            'useDefaultAudioInput',
            'useDefaultAudioOutput',
          ]),
        );
      },
    );

    test(
      'finishClip and stopRecording handle wav bytes, null, and error',
      () async {
        debugDefaultTargetPlatformOverride = TargetPlatform.windows;
        final wavBytes = Uint8List.fromList(<int>[82, 73, 70, 70, 1, 2, 3, 4]);
        var clipMode = 'ok';
        messenger.setMockMethodCallHandler(_speechChannel, (call) async {
          if (call.method == 'stopRecording') {
            return <String, Object?>{
              'mime': 'audio/wav',
              'filename': 'recording.wav',
              'bytes': wavBytes,
            };
          }
          if (call.method == 'finishClip') {
            return switch (clipMode) {
              'ok' => <String, Object?>{
                'mime': 'audio/wav',
                'filename': 'clip.wav',
                'bytes': wavBytes,
              },
              'overflow' => <String, Object?>{'native_error': 'overflow'},
              'unavailable' => <String, Object?>{
                'native_error': 'unavailable',
              },
              _ => null,
            };
          }
          return null;
        });

        final audio = createWindowsSpeechAudioForTest() as WindowsSpeechAudio;
        final stopped = await audio.stopRecording();
        expect(stopped, isNotNull);
        expect(stopped!.mime, 'audio/wav');
        expect(stopped.filename, 'recording.wav');
        expect(stopped.bytes, wavBytes);

        final clip = await audio.finishClip();
        expect(clip, isNotNull);
        expect(clip!.filename, 'clip.wav');

        clipMode = 'null';
        expect(await audio.finishClip(), isNull);

        clipMode = 'overflow';
        await expectLater(audio.finishClip(), throwsFormatException);

        clipMode = 'unavailable';
        await expectLater(audio.finishClip(), throwsFormatException);
      },
    );

    test(
      'incrementalPcmState, waitIncrementalPcm, peek, and rotate',
      () async {
        debugDefaultTargetPlatformOverride = TargetPlatform.windows;
        final pcmPayload = base64Encode(Uint8List(32)); // 16 samples * 2 bytes
        messenger.setMockMethodCallHandler(_speechChannel, (call) async {
          return switch (call.method) {
            'incrementalPcmState' || 'waitIncrementalPcm' => <String, Object?>{
              'capture_epoch': 2,
              'sample_rate': 16000,
              'buffered_samples': 16,
              'received_samples': 16,
              'sample_offset': 0,
              'next_sequence': 1,
              'active': true,
              'fault': null,
              'cleanup_pending': false,
              'max_stream_samples': maxIncrementalPcmSamples,
              'max_chunk_samples': maxIncrementalPcmChunkSamples,
            },
            'peekIncrementalPcm' => <String, Object?>{
              'capture_epoch': 2,
              'sequence': 1,
              'sample_offset': 0,
              'sample_count': 16,
              'sample_rate': 16000,
              'user_speaking': true,
              'pcm16_base64': pcmPayload,
            },
            'rotateIncrementalPcm' => <String, Object?>{
              'schema_version': '1.0',
              'protocol': 'browser_pcm_segment_v1',
              'original': <String, Object?>{
                'capture_epoch': 2,
                'next_sequence': 1,
                'sample_offset': 0,
              },
              'capture_epoch': 3,
            },
            _ => null,
          };
        });

        final audio = createWindowsSpeechAudioForTest() as WindowsSpeechAudio;
        final state = await audio.incrementalPcmState();
        expect(state.epoch, 2);
        expect(state.bufferedSamples, 16);
        expect(state.active, isTrue);

        final waited = await audio.waitIncrementalPcm(2);
        expect(waited.epoch, 2);

        final packet = await audio.peekIncrementalPcm();
        expect(packet, isNotNull);
        expect(packet!.continues(state), isTrue);
        expect(packet.userSpeaking, isTrue);

        final boundary = IncrementalPcmBoundary.fromState(state);
        final rotated = await audio.rotateIncrementalPcm(boundary);
        expect(rotated.epoch, 3);
        expect(rotated.original.matches(boundary), isTrue);
      },
    );
  });

  group('dev.kinaiya/device_credential_v1 (NativeDeviceStore)', () {
    test(
      'reads, writes, and clears DPAPI-backed credential on Windows',
      () async {
        debugDefaultTargetPlatformOverride = TargetPlatform.windows;
        String? stored;
        final calls = <MethodCall>[];
        messenger.setMockMethodCallHandler(_credChannel, (call) async {
          calls.add(call);
          switch (call.method) {
            case 'read':
              return stored;
            case 'write':
              stored = call.arguments as String;
              return null;
            case 'clear':
              stored = null;
              return null;
            default:
              return null;
          }
        });

        const store = NativeDeviceStore();
        expect(await store.read(), isNull);
        const saved = SavedDevice(
          sessionUrl: 'http://127.0.0.1:8760',
          agentUrl: 'http://127.0.0.1:8761',
          converseUrl: 'http://127.0.0.1:8762',
          decisionsUrl: 'http://127.0.0.1:8763',
          credential: 'kny_refr_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
        );
        await store.write(saved);
        final reloaded = await store.read();
        expect(reloaded, isNotNull);
        expect(reloaded!.credential, saved.credential);
        expect(reloaded.sessionUrl, saved.sessionUrl);

        await store.clear();
        expect(await store.read(), isNull);
        expect(
          calls.map((c) => c.method),
          <String>['read', 'write', 'read', 'clear', 'read'],
        );
      },
    );
  });

  group('dev.kinaiya/presentation_storage_v1', () {
    test(
      'createPresentationStorage uses NativePresentationStorage on Windows',
      () async {
        debugDefaultTargetPlatformOverride = TargetPlatform.windows;
        if (Platform.isWindows) {
          expect(
            presentation_storage.createPresentationStorage(),
            isA<NativePresentationStorage>(),
          );
        }
        String? persisted;
        messenger.setMockMethodCallHandler(_presChannel, (call) async {
          if (call.method == 'read') return persisted;
          if (call.method == 'write') {
            persisted = (call.arguments as Map)['snapshot'] as String;
            return null;
          }
          return null;
        });
        final storage = NativePresentationStorage();
        expect(storage.persistent, isTrue);
        await storage.write('{"theme":"moonlit"}');
        expect(await storage.read(), '{"theme":"moonlit"}');
      },
    );
  });

  group('kinaiya/distribution (ReleasePageLauncher)', () {
    test(
      'invokes openReleasePage only for official GitHub release URLs',
      () async {
        debugDefaultTargetPlatformOverride = TargetPlatform.windows;
        final calls = <MethodCall>[];
        messenger.setMockMethodCallHandler(_distChannel, (call) async {
          calls.add(call);
          return true;
        });
        const launcher = ReleasePageLauncher();
        const official =
            'https://github.com/rgoza1996/Kinaiya/releases/tag/v1.2.3';
        expect(await launcher.open(official), isTrue);
        expect(
          await launcher.open('https://evil.example.com/releases/tag/v1.2.3'),
          isFalse,
        );
        expect(calls, hasLength(1));
        expect(calls.single.method, 'openReleasePage');
        expect(calls.single.arguments, official);
      },
    );
  });
}

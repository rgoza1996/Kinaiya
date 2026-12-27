import 'dart:async';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';

const _speechChannel = MethodChannel('dev.kinaiya/speech_audio_v1');
const _presChannel = MethodChannel('dev.kinaiya/presentation_storage_v1');

Future<void> testExecutable(FutureOr<void> Function() testMain) async {
  TestWidgetsFlutterBinding.ensureInitialized();
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  // Under headless `flutter test` on Windows, no native C++ runner is attached.
  // Provide honest MissingPluginException defaults so unregistered channels do
  // not stall FakeAsync widget tests; channel tests override these mocks.
  messenger.setMockMethodCallHandler(_speechChannel, (_) async {
    throw MissingPluginException('No native speech audio runner in test');
  });
  messenger.setMockMethodCallHandler(_presChannel, (_) async {
    throw MissingPluginException(
      'No native presentation storage runner in test',
    );
  });
  await testMain();
}

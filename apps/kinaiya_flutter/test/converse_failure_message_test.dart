import 'package:flutter_test/flutter_test.dart';
import 'package:kinaiya_flutter/api/client.dart';

void main() {
  String shown(Object? error) =>
      ConverseEvent('error', {'type': 'error', 'error': error}).failureMessage;

  test('OpenRouter failures say what to do', () {
    expect(shown('OpenRouterConversationTooLong'), contains('too long'));
    expect(shown('OpenRouterKeyRejected'), contains('API key'));
    expect(shown('OpenRouterCreditsRequired'), contains('credit'));
    expect(shown('OpenRouterModelUnavailable'), contains('model ID'));
    expect(shown('OpenRouterRateLimited'), contains('Wait'));
    expect(shown('OpenRouterError'), contains('refused'));
  });

  test('any other failure stays generic and never shows the raw name', () {
    for (final error in ['ProviderError', 'private words', null]) {
      expect(shown(error), 'Kinaiya could not reply. Please try again.');
    }
  });
}

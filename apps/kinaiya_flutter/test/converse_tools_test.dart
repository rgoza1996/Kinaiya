import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:kinaiya_flutter/api/client.dart';
import 'package:kinaiya_flutter/ui/converse_tools.dart';

final _switch = find.byKey(const ValueKey('converse-tools-switch'));
final _notice = find.byKey(const ValueKey('converse-tools-notice'));

Future<void> _pump(
  WidgetTester tester,
  Future<http.Response> Function(http.Request) handle,
) async {
  final client = KinaiyaClient(
    sessionBase: 'https://session.invalid',
    agentBase: 'https://agent.invalid',
    converseBase: 'https://converse.invalid',
    ownerToken: 'synthetic-owner',
    httpClient: MockClient(handle),
  );
  addTearDown(client.close);
  await tester.pumpWidget(
    MaterialApp(
      home: Scaffold(
        body: ConverseToolsSwitch(client: client, active: () => true),
      ),
    ),
  );
  await tester.pumpAndSettle();
}

http.Response _settings(bool enabled, int revision, {bool supported = true}) =>
    http.Response(
      jsonEncode({
        'contract_version': 1,
        'enabled': enabled,
        'revision': revision,
        'model_supported': supported,
        'tools': ['get_current_time', 'search_conversation'],
      }),
      200,
    );

bool _value(WidgetTester tester) =>
    tester.widget<SwitchListTile>(_switch).value;

void main() {
  testWidgets('starts off and moves only after the host confirms', (
    tester,
  ) async {
    final sent = <Object?>[];
    await _pump(tester, (request) async {
      expect(request.url.path, '/v1/converse/options/tools');
      expect(request.headers['Authorization'], 'Bearer synthetic-owner');
      if (request.method == 'GET') return _settings(false, 3);
      sent.add(jsonDecode(request.body));
      return _settings(true, 4);
    });
    expect(_value(tester), isFalse);
    await tester.tap(_switch);
    await tester.pumpAndSettle();
    expect(sent, [
      {'enabled': true, 'expected_revision': 3},
    ]);
    expect(_value(tester), isTrue);
    expect(_notice, findsNothing);
  });

  testWidgets('a conflict is shown and refresh reads the real value', (
    tester,
  ) async {
    var reads = 0;
    await _pump(
      tester,
      (request) async => request.method == 'POST'
          ? http.Response('{"detail":"changed"}', 409)
          : _settings(reads++ > 0, 1),
    );
    await tester.tap(_switch);
    await tester.pumpAndSettle();
    expect(_value(tester), isFalse);
    expect(tester.widget<Text>(_notice).data, contains('another device'));
    await tester.tap(find.byKey(const ValueKey('converse-tools-refresh')));
    await tester.pumpAndSettle();
    expect(_value(tester), isTrue);
  });

  testWidgets('an older host or unsupported model is explained', (
    tester,
  ) async {
    await _pump(tester, (_) async => http.Response('{}', 404));
    expect(tester.widget<SwitchListTile>(_switch).onChanged, isNull);
    expect(tester.widget<Text>(_notice).data, contains('Update the Converse'));
    await tester.pumpWidget(const SizedBox.shrink());
    await _pump(tester, (_) async => _settings(false, 0, supported: false));
    expect(tester.widget<Text>(_notice).data, contains('cannot use tools yet'));
  });
}

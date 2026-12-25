import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:kinaiya_flutter/config/connection.dart';
import 'package:kinaiya_flutter/config/device_pairing.dart';
import 'package:kinaiya_flutter/state/app_state.dart';
import 'package:kinaiya_flutter/ui/setup_dialog.dart';

import 'provider_consent_test.dart' show localProvider, verifyClient;

const hostUrl = 'https://host.example';
const ownerToken = 'synthetic-owner-token-never-stored';
final phoneId = 'a' * 32, tabletId = 'b' * 32;

class MemoryStore implements DeviceStore {
  String? raw;
  bool broken = false;

  @override
  Future<SavedDevice?> read() async => SavedDevice.decode(raw);
  @override
  Future<void> write(SavedDevice device) async {
    if (broken) throw PlatformException(code: 'credential_unavailable');
    raw = device.encode();
  }

  @override
  Future<void> clear() async => raw = null;
}

/// Synthetic host: one valid code, sessions numbered per issue.
class FakeHost {
  final requests = <http.Request>[];
  final revoked = <String>{};
  int sessions = 0;
  bool offline = false, unpaired = false;

  late final client = MockClient((request) async {
    requests.add(request);
    if (offline) throw http.ClientException('offline');
    final body = request.body.isEmpty ? null : jsonDecode(request.body) as Map;
    http.Response json(Object value, [int status = 200]) =>
        http.Response(jsonEncode(value), status);
    Map<String, Object?> session() => {
      'device_id': phoneId,
      'session_token': 'kny_sess_${'${++sessions}'.padLeft(40, 'x')}',
      'expires_at': 1,
      'refresh_expires_at': 1,
    };
    http.Response denied() =>
        json({'detail': 'Pairing refused', 'code': 'LocalSignInDenied'}, 403);
    switch (request.url.path) {
      case '/v1/owner/pairings':
        return json({'pairing_code': 'ABCD-2345', 'expires_at': 1766600000});
      case '/v1/owner/pairings/redeem':
        if (body!['code'] != 'ABCD-2345') return denied();
        return json({...session(), 'refresh_token': 'kny_refr_${'r' * 48}'});
      case '/v1/owner/devices/renew':
        return unpaired ? denied() : json(session());
      case '/v1/owner/devices' || final String _:
        final parts = request.url.pathSegments;
        if (parts.last == 'revoke') revoked.add(parts[3]);
        return json({
          'devices': [
            for (final (id, name) in [
              (phoneId, 'Android device'),
              (tabletId, 'web_browser'),
            ])
              if (!revoked.contains(id))
                {
                  'device_id': id,
                  'device_name': name,
                  'created_at': 1766000000,
                  'last_used_at': null,
                  'expires_at': 1769000000,
                },
          ],
        });
    }
  });
}

ConnectionProfile target([String token = '']) => ConnectionProfile(
  sessionUrl: hostUrl,
  agentUrl: '$hostUrl:8761',
  converseUrl: '$hostUrl:8762',
  ownerToken: token,
);

void main() {
  late MemoryStore store;
  late FakeHost host;
  late DevicePairing pairing;
  late DateTime now;

  setUp(() {
    store = MemoryStore();
    host = FakeHost();
    pairing = DevicePairing(store, httpClient: host.client);
    now = DateTime(2026);
  });

  // A new AppState and DevicePairing over the same storage is an app restart.
  AppState launch() {
    final restarted = DevicePairing(store, httpClient: host.client);
    return AppState(
      artifactNow: () => now,
      devicePairing: restarted,
      localSignInExchange: restarted.signIn,
    )..clientFactory = (_) => verifyClient(providerFor: (_) => localProvider());
  }

  Future<void> open(WidgetTester tester, AppState state) async {
    tester.view.physicalSize = const Size(412, 900) * 2;
    tester.view.devicePixelRatio = 2;
    addTearDown(tester.view.reset);
    addTearDown(state.dispose);
    await tester.pumpWidget(
      MaterialApp(
        key: UniqueKey(),
        home: Scaffold(body: SetupDialog(state: state, embedded: true)),
      ),
    );
    await tester.pump();
    await tester.pump();
  }

  Future<void> tapKey(WidgetTester tester, String key) async {
    final target = find.byKey(Key(key));
    await tester.ensureVisible(target);
    await tester.tap(target);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 500));
  }

  test('a code signs in once and later launches need nothing', () async {
    final first = await pairing.pair(' ABCD-2345 ', target());
    expect(first.toConnectionProfile().sessionUrl, hostUrl);
    final redeem = host.requests.single;
    expect(redeem.headers, isNot(contains('Authorization')));
    expect(redeem.followRedirects, isFalse);
    expect(store.raw, isNot(contains(first.ownerToken)));

    host.requests.clear();
    final later = await DevicePairing(store, httpClient: host.client).signIn();
    expect(later.ownerToken, isNot(first.ownerToken));
    expect(
      later.toConnectionProfile().ownerIdentity,
      first.toConnectionProfile().ownerIdentity,
    );
    final renew = host.requests.single;
    expect('${renew.url}', '$hostUrl/v1/owner/devices/renew');
    expect(renew.followRedirects, isFalse);
  });

  test('outage keeps the pairing; refusal asks for a new code', () async {
    await pairing.pair('ABCD-2345', target());
    host.offline = true;
    await expectLater(
      pairing.signIn(),
      throwsA(
        isA<LocalSignInException>().having(
          (e) => e.proofRejected,
          'proofRejected',
          isFalse,
        ),
      ),
    );
    host
      ..offline = false
      ..unpaired = true;
    await expectLater(
      pairing.signIn(),
      throwsA(
        isA<LocalSignInException>().having(
          (e) => e.message,
          'message',
          allOf(contains('no longer paired'), contains('kinaiya pair')),
        ),
      ),
    );
    expect(pairing.saved?.sessionUrl, hostUrl);
  });

  test(
    'a device that cannot store its credential is not left paired',
    () async {
      store.broken = true;
      await expectLater(
        pairing.pair('ABCD-2345', target()),
        throwsA(isA<LocalSignInException>()),
      );
      expect(host.revoked, {phoneId});
      expect(pairing.saved, isNull);
    },
  );

  test('damaged or insecure saved values are ignored', () {
    final good = SavedDevice(
      sessionUrl: hostUrl,
      agentUrl: hostUrl,
      converseUrl: hostUrl,
      credential: 'kny_refr_${'r' * 48}',
    ).encode();
    expect(SavedDevice.decode(good), isNotNull);
    for (final bad in [
      '',
      '[]',
      good.replaceAll('kny_refr_', 'kny_sess_'),
      good.replaceAll('https:', 'http:'),
      good.replaceAll('"version":1', '"version":2'),
    ]) {
      expect(SavedDevice.decode(bad), isNull, reason: bad);
    }
  });

  test('native storage uses only its fixed channel', () async {
    TestWidgetsFlutterBinding.ensureInitialized();
    const channel = MethodChannel('dev.kinaiya/device_credential_v1');
    final messenger =
        TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
    String? kept;
    messenger.setMockMethodCallHandler(channel, (call) async {
      if (call.method == 'write') kept = call.arguments as String;
      if (call.method == 'clear') kept = null;
      return call.method == 'read' ? kept : null;
    });
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
    final native = DevicePairing(
      const NativeDeviceStore(),
      httpClient: host.client,
    );
    await native.pair('ABCD-2345', target());
    expect(kept, contains('kny_refr_'));
    await native.signIn();
    await native.forget();
    expect(kept, isNull);
  });

  test('a page without a launch host uses the remembered browser', () async {
    Future<LocalSignInResult> missing() async =>
        throw const LocalSignInException('Local host request failed (404).');
    await expectLater(
      signInFromBrowser(pairing, launch: missing),
      throwsA(
        isA<LocalSignInException>().having(
          (e) => e.message,
          'message',
          contains('404'),
        ),
      ),
    );
    await pairing.pair('ABCD-2345', target());
    final session = await signInFromBrowser(pairing, launch: missing);
    expect(session.ownerToken, startsWith('kny_sess_'));

    // The launch host's own refusal is final.
    host.requests.clear();
    await expectLater(
      signInFromBrowser(
        pairing,
        launch: () async => throw const LocalSignInException(
          'Expired',
          code: 'LocalSignInExpired',
        ),
      ),
      throwsA(isA<LocalSignInException>()),
    );
    expect(host.requests, isEmpty);
  });

  testWidgets('a phone pairs with a code, restarts signed in, and signs out', (
    tester,
  ) async {
    var state = launch();
    await open(tester, state);
    expect(find.text('Pair this device'), findsOneWidget);
    expect(find.textContaining('kinaiya pair'), findsOneWidget);
    expect(find.textContaining('Load local access token'), findsNothing);

    // Connect without a code explains the code, not an unreachable export.
    await tester.tap(
      find.byKey(const ValueKey('setup-connect-primary-action')),
    );
    await tester.pump();
    expect(
      tester
          .widget<Text>(find.byKey(const ValueKey('setup-validation-error')))
          .data,
      pairingHelp,
    );
    await tester.tap(find.byKey(const ValueKey('setup-validation-alert-ok')));
    await tester.pump();

    for (final label in ['Session', 'Agent', 'Converse']) {
      await tester.enterText(
        find.widgetWithText(TextField, '$label service URL'),
        hostUrl,
      );
    }
    final code = find.byKey(const Key('pair-device-code'));
    await tester.enterText(code, 'WRONG-CODE');
    await tapKey(tester, 'pair-device-submit');
    expect(state.sessionAuthenticated, isFalse);
    expect(find.text('Pairing refused'), findsOneWidget);
    await tester.enterText(code, 'ABCD-2345');
    await tapKey(tester, 'pair-device-submit');
    expect(state.sessionAuthenticated, isTrue);
    expect(find.text('This device stays signed in'), findsOneWidget);
    state.disconnect();

    state = launch();
    await open(tester, state);
    await tester.pump(const Duration(milliseconds: 500));
    expect(state.sessionAuthenticated, isTrue);
    expect(state.connection!.sessionUrl, hostUrl);

    await tapKey(tester, 'pair-device-forget');
    await tester.pump(const Duration(milliseconds: 500));
    expect(host.revoked, {phoneId});
    expect(store.raw, isNull);
    expect(state.connection, isNull);
    expect(find.text('Pair this device'), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('a saved credential is never sent to an edited address', (
    tester,
  ) async {
    await pairing.pair('ABCD-2345', target());
    host.offline = true;
    final state = launch();
    await open(tester, state);
    expect(find.byKey(const Key('pair-device-retry')), findsOneWidget);
    final session = find.widgetWithText(TextField, 'Session service URL');
    expect(tester.widget<TextField>(session).controller!.text, hostUrl);
    await tester.enterText(session, 'https://other.example');
    host
      ..offline = false
      ..requests.clear();
    await tester.tap(
      find.byKey(const ValueKey('setup-connect-primary-action')),
    );
    await tester.pump();
    expect(host.requests, isEmpty);
    expect(
      find.byKey(const ValueKey('setup-validation-error')),
      findsOneWidget,
    );
  });

  testWidgets('one manual owner token is enough and is not stored', (
    tester,
  ) async {
    final state = launch();
    addTearDown(state.dispose);
    await state.connectAndRemember(target(ownerToken));
    expect(state.sessionAuthenticated, isTrue);
    expect(state.deviceNotice, isNull);
    expect(store.raw, isNot(contains(ownerToken)));
    state.disconnect();

    final restarted = launch();
    addTearDown(restarted.dispose);
    expect(await restarted.attemptLocalSignIn(), isTrue);
    restarted.disconnect();

    store
      ..raw = null
      ..broken = true;
    await state.connectAndRemember(target(ownerToken));
    expect(state.sessionAuthenticated, isTrue);
    expect(state.deviceNotice, contains('not remembered'));
    state.disconnect();
  });

  testWidgets('a long-running app renews without losing its drafts', (
    tester,
  ) async {
    final state = launch();
    addTearDown(state.dispose);
    await state.pairDevice('ABCD-2345', target());
    state.converseDraft = 'unsent words';
    final before = state.connection!.ownerToken;

    now = now.add(const Duration(hours: 6));
    await tester.pump(const Duration(minutes: 1));
    expect(state.connection!.ownerToken, before);

    // The phone slept past the limit and its host is briefly away.
    now = now.add(const Duration(hours: 5));
    host.offline = true;
    await tester.pump(const Duration(minutes: 1));
    expect(state.connection!.ownerToken, before);
    host.offline = false;
    await tester.pump(const Duration(minutes: 1));
    await tester.pump();
    expect(state.connection!.ownerToken, isNot(before));
    expect(state.sessionAuthenticated, isTrue);
    expect(state.converseDraft, 'unsent words');

    host.unpaired = true;
    now = now.add(const Duration(hours: 8));
    await tester.pump(const Duration(minutes: 1));
    await tester.pump();
    expect(state.sessionAuthenticated, isFalse);
    expect(state.localSignInError, contains('no longer paired'));
  });

  testWidgets('a signed-in owner issues a code and revokes a device', (
    tester,
  ) async {
    final state = launch();
    await state.pairDevice('ABCD-2345', target());
    await open(tester, state);
    await tapKey(tester, 'manage-devices');
    expect(find.text('This device'), findsOneWidget);
    expect(find.text('Web browser'), findsOneWidget);
    expect(find.byKey(Key('revoke-$phoneId')), findsNothing);

    await tapKey(tester, 'issue-pairing-code');
    expect(
      tester
          .widget<SelectableText>(find.byKey(const Key('issued-pairing-code')))
          .data,
      'ABCD-2345',
    );
    expect(
      host.requests.last.headers['Authorization'],
      'Bearer ${state.connection!.ownerToken}',
    );
    await tapKey(tester, 'revoke-$tabletId');
    expect(host.revoked, {tabletId});
    expect(find.text('Web browser'), findsNothing);
    state.disconnect();
  });
}

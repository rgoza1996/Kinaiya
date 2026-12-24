import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:kinaiya_flutter/api/client.dart';
import 'package:kinaiya_flutter/api/converse_model_client.dart';
import 'package:kinaiya_flutter/api/provider_client.dart';
import 'package:kinaiya_flutter/api/provider_settings.dart';
import 'package:kinaiya_flutter/config/options_navigation.dart';
import 'package:kinaiya_flutter/presentation/controller.dart';
import 'package:kinaiya_flutter/state/app_state.dart';
import 'package:kinaiya_flutter/ui/options_openrouter.dart';
import 'package:kinaiya_flutter/ui/options_workspace.dart';
import 'package:kinaiya_flutter/ui/settings_controls.dart';

const _key = 'synthetic-openrouter-key';
const _state =
    'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const _local = {
  'schema_version': '1.0',
  'provider': 'local',
  'model': 'host-model',
  'local': true,
  'streaming': true,
};

Map<String, Object?> _model(String id, {String reasoning = 'none'}) => {
  'id': id,
  'name': 'Name of $id',
  'context_tokens': 128000,
  'max_output_tokens': 16384,
  'tools': true,
  'reasoning': reasoning,
  'input_price': '0.15',
  'output_price': '0.6',
};

/// A host that keeps profiles, one key and a Converse selection.
class _Host {
  final requests = <String>[];
  final profiles = <String, Map<String, Object?>>{};
  final keys = <String>[];
  Map<String, Object?> selection = {
    'source': 'host',
    'catalog_binding': null,
    'reasoning': null,
  };
  int catalogRevision = 0, converseRevision = 0;
  String listStatus = 'ok';
  bool busy = false;

  /// Applies the next matching write, then loses its reply.
  String? loseReply;

  /// Loses the next selection before it is applied.
  bool dropSelection = false;
  final sentSelections = <String>[];
  final _receipts = <String, Map<String, Object?>>{};

  String get _generation => '${keys.length}'.padLeft(32, '0');
  bool _current(Map<String, Object?> profile) =>
      ((profile['config'] as Map)['credential'] as Map)['generation'] ==
      _generation;
  Map<String, Object?> _binding(Map<String, Object?> profile) => {
    for (final name in ['id', 'generation', 'configuration_sha256'])
      name: profile[name],
  };
  Map<String, Object?>? get selected =>
      profiles[(selection['catalog_binding'] as Map?)?['id']];

  /// Whether Converse could answer now: its exact profile and key still exist.
  bool get works =>
      selection['source'] == 'host' ||
      (jsonEncode(_binding(selected!)) ==
              jsonEncode(selection['catalog_binding']) &&
          _current(selected!));

  Map<String, Object?> _catalog() => {
    'schema_version': '1.0',
    'revision': catalogRevision,
    'change_boundary': 'role_owner',
    'credential_reference_boundary': 'explicit_registration_snapshot',
    'profiles': [
      for (final profile in profiles.values)
        {
          ...profile,
          'removed': false,
          'credential_available': _current(profile),
          'capability': {
            'declared_roles': ['agent', 'converse', 'decisions', 'auxiliary'],
            'supported_inputs': ['text'],
            'measured_complete_interface': false,
            'measured_stream_interface': false,
            'qualification': 'not_checked',
            'readiness': 'unknown',
          },
        },
    ],
    'credentials': [
      if (keys.isNotEmpty)
        {
          'id': 'openrouter-chat',
          'generation': _generation,
          'removed': false,
          'source': 'imported',
          'reference': null,
          'available': true,
          'availability_scope': 'stored_key_only',
          'readiness': 'unknown',
        },
    ],
    'known_references': <Object?>[],
    'limits': {
      'profiles': 32,
      'profile_generations': 64,
      'credentials': 32,
      'credential_generations': 32,
      'receipts': 10000,
    },
  };

  Map<String, Object?> _converse() => {
    'schema_version': '1.0',
    'instance_id': '01234567-89ab-4cde-8abc-0123456789ab',
    'revision': converseRevision,
    'state_token': _state,
    'selection': selection,
    'selected_info': _local,
    'selected_reasoning': null,
    'selected_error': null,
    'host': {'provider': _local, 'reasoning': null, 'selectable': true},
    'catalog_profiles': [
      for (final profile in profiles.values)
        {
          'id': profile['id'],
          'label': profile['label'],
          'catalog_binding': _binding(profile),
          'selectable': _current(profile),
          'provider': {
            ..._local,
            'provider': 'openai-compatible',
            'model': (profile['config'] as Map)['model'],
            'local': false,
          },
          'reasoning': (profile['config'] as Map)['reasoning_effort'],
          'reasoning_options': ['none', 'low'],
          'reason': 'Readiness is unverified',
          'qualification': 'not_checked',
          'readiness': 'unknown',
        },
    ],
    'catalog_error': null,
    'busy': busy,
    'operation_state': {
      for (final name in [
        'preparing',
        'text',
        'text_admitting',
        'windows',
        'speech',
        'stt',
        'stt_cleanup',
        'native_audio',
        'playback_pending',
        'memory_pending',
        'leases',
        'cleanup_pending',
        'cleanup_failed',
      ])
        name: 0,
    },
    'change_boundary': 'settled_converse_operations',
    'qualification': 'not_checked',
    'readiness': 'unknown',
    'limits': {'leases': 64, 'receipts': 10000},
  };

  Map<String, Object?> _change(Map<String, Object?> body) {
    catalogRevision++;
    final Map<String, Object?> result;
    if (body['operation'] == 'credential_import') {
      keys.add(body['key'] as String);
      result = {'id': body['credential_id'], 'generation': _generation};
    } else {
      final id = body['profile_id'] as String;
      final config = providerConfig(body['config']);
      profiles[id] = {
        'id': id,
        'label': body['label'],
        'generation': (profiles[id]?['generation'] as int? ?? 0) + 1,
        'configuration_sha256': providerConfigurationDigest(config),
        'config': config,
      };
      result = _binding(profiles[id]!);
    }
    return {
      'schema_version': '1.0',
      'status': 'catalog_saved',
      'revision': catalogRevision,
      'idempotency_key': body['idempotency_key'],
      'operation': body['operation'],
      'result': {...result, 'removed': false},
      'change_boundary': 'role_owner',
    };
  }

  Map<String, Object?> _select(Map<String, Object?> body) {
    converseRevision++;
    selection = body['selection'] as Map<String, Object?>;
    return {
      'schema_version': '1.0',
      'status': 'model_selection_saved',
      'role': 'converse',
      'idempotency_key': body['idempotency_key'],
      'expected_revision': body['expected_revision'],
      'expected_state': body['expected_state'],
      'revision': converseRevision,
      'selection': selection,
      'change_boundary': 'settled_converse_operations',
    };
  }

  Future<http.Response> answer(http.Request request) async {
    final path = request.url.path;
    requests.add('${request.method} $path');
    final body = request.method == 'POST'
        ? jsonDecode(request.body) as Map<String, Object?>
        : const <String, Object?>{};
    Object? reply;
    if (path == '/v1/providers') {
      reply = _catalog();
    } else if (path == '/v1/providers/openrouter/models') {
      expect(body, {
        'credential': {'id': 'openrouter-chat', 'generation': _generation},
      });
      reply = {
        'schema_version': '1.0',
        'status': listStatus,
        'base_url': 'https://openrouter.ai/api/v1',
        'truncated': false,
        'models': [
          if (listStatus == 'ok') ...[
            for (final id in ['a/one', 'b/two']) _model(id),
            _model('c/thinker', reasoning: 'medium'),
            for (var i = 0; i < 100; i++) _model('z/extra-$i'),
          ],
        ],
      };
    } else if (path == '/v1/converse/options/model' &&
        request.method == 'GET') {
      reply = _converse();
    } else if (request.method == 'POST') {
      if (path == '/v1/converse/options/model') {
        sentSelections.add(request.body);
        if (dropSelection) {
          dropSelection = false;
          throw http.ClientException('lost');
        }
      }
      reply = _receipts[body['idempotency_key'] as String] =
          path == '/v1/providers/changes' ? _change(body) : _select(body);
      if (loseReply == path) {
        loseReply = null;
        throw http.ClientException('lost');
      }
    } else {
      reply = _receipts[request.url.pathSegments.last];
    }
    return http.Response(
      jsonEncode(reply ?? {}),
      reply == null ? 404 : 200,
      headers: {'content-type': 'application/json'},
    );
  }
}

Future<void> _show(
  WidgetTester tester,
  _Host host, {
  bool cloud = true,
  VoidCallback? privacy,
}) async {
  tester.view.physicalSize = const Size(400, 1000);
  tester.view.devicePixelRatio = 1;
  addTearDown(tester.view.reset);
  final owner = '${host.hashCode}'.padLeft(64, 'a');
  await tester.pumpWidget(
    MaterialApp(
      home: Scaffold(
        body: SingleChildScrollView(
          child: OptionsOpenRouter(
            key: UniqueKey(),
            providers: ProviderApi(
              baseUrl: 'http://127.0.0.1:8760',
              ownerToken: owner,
              clientFactory: () => MockClient(host.answer),
            ),
            converse: ConverseModelsApi(
              baseUrl: 'http://127.0.0.1:8762',
              ownerToken: owner,
              clientFactory: () => MockClient(host.answer),
            ),
            active: () => true,
            currentModel: null,
            cloudAllowed: cloud,
            onOpenPrivacy: privacy ?? () {},
            onInvalidate: () {},
            onSettled: () async {},
          ),
        ),
      ),
    ),
  );
  expect(host.requests, isEmpty, reason: 'closed panels read nothing');
  await tester.tap(find.text('OpenRouter'));
  await tester.pumpAndSettle();
}

Future<void> _paste(WidgetTester tester, String key) async {
  await tester.enterText(find.byKey(const ValueKey('openrouter-key')), key);
  await tester.tap(find.byKey(const ValueKey('openrouter-connect')));
  await tester.pumpAndSettle();
}

Future<void> _pick(WidgetTester tester, String id) async {
  await tester.enterText(find.byKey(const ValueKey('openrouter-search')), id);
  await tester.pump();
  await tester.tap(find.byKey(ValueKey(('openrouter-model', id))));
  await tester.pumpAndSettle();
}

void main() {
  testWidgets('a pasted key and one tap put a model in use', (tester) async {
    final host = _Host();
    await _show(tester, host);
    await _paste(tester, ' $_key\n');
    expect(host.keys, [_key]);
    expect(find.text('Search 103 models'), findsOneWidget);
    expect(
      find.text(r'$0.15 in / $0.60 out per 1M tokens · 128K context · Tools'),
      findsWidgets,
    );
    await _pick(tester, 'b/two');
    expect(find.text('Converse uses b/two'), findsOneWidget);
    expect(host.works, isTrue);
    expect(host.selected!['config'], {
      'kind': 'compatible',
      'base_url': 'https://openrouter.ai/api/v1',
      'model': 'b/two',
      'allow_cloud': true,
      'credential': {
        'id': 'openrouter-chat',
        'generation': '1'.padLeft(32, '0'),
      },
      'max_tokens': 2048,
      'context_tokens': null,
      'reasoning_effort': 'none',
      'timeout_s': 90,
    });
  });

  testWidgets('a saved key goes straight to the models', (tester) async {
    final host = _Host()..keys.add(_key);
    await _show(tester, host);
    expect(find.byKey(const ValueKey('openrouter-key')), findsNothing);
    await _pick(tester, 'c/thinker');
    expect((host.selected!['config'] as Map)['reasoning_effort'], 'medium');
  });

  testWidgets('switching never breaks the model in use or wears out profiles', (
    tester,
  ) async {
    final host = _Host()..keys.add(_key);
    await _show(tester, host);
    await _pick(tester, 'a/one');
    host.busy = true;
    await _pick(tester, 'b/two');
    expect(find.textContaining('still replying'), findsOneWidget);
    expect((host.selected!['config'] as Map)['model'], 'a/one');
    expect(host.works, isTrue);
    host.busy = false;
    for (final id in ['b/two', 'a/one', 'b/two', 'a/one']) {
      await _pick(tester, id);
      expect((host.selected!['config'] as Map)['model'], id);
      expect(host.works, isTrue);
    }
    expect(
      [for (final profile in host.profiles.values) profile['generation']],
      [1, 1],
    );
  });

  testWidgets('a replaced key keeps the same model working', (tester) async {
    final host = _Host()..keys.add(_key);
    await _show(tester, host);
    await _pick(tester, 'a/one');
    await tester.tap(find.text('Replace key'));
    await tester.pumpAndSettle();
    await _paste(tester, 'synthetic-second-key');
    expect(host.keys, hasLength(2));
    expect((host.selected!['config'] as Map)['model'], 'a/one');
    expect(host.works, isTrue);
  });

  testWidgets('a rejected key asks for another one', (tester) async {
    final host = _Host()..listStatus = 'key_rejected';
    await _show(tester, host);
    await _paste(tester, 'two words');
    expect(host.keys, isEmpty);
    await _paste(tester, _key);
    expect(find.textContaining('did not accept this key'), findsOneWidget);
    host.listStatus = 'ok';
    await _paste(tester, 'synthetic-second-key');
    expect(find.text('Search 103 models'), findsOneWidget);
  });

  testWidgets('local-only privacy is explained and never changed here', (
    tester,
  ) async {
    var opened = 0;
    await _show(tester, _Host(), cloud: false, privacy: () => opened++);
    expect(find.byKey(const ValueKey('openrouter-privacy')), findsOneWidget);
    await tester.tap(find.text('Open privacy setting'));
    expect(opened, 1);
  });

  testWidgets('lost replies are settled from receipts, not repeated', (
    tester,
  ) async {
    for (final path in [
      '/v1/providers/changes',
      '/v1/converse/options/model',
    ]) {
      final host = _Host()
        ..keys.add(_key)
        ..loseReply = path;
      await _show(tester, host);
      await _pick(tester, 'a/one');
      expect(find.text('Converse uses a/one'), findsOneWidget, reason: path);
      expect(host.requests.where((item) => item == 'POST $path'), hasLength(1));
      expect(host.works, isTrue);
    }
  });

  testWidgets('an unconfirmed key must be pasted again', (tester) async {
    final host = _Host()..loseReply = '/v1/providers/changes';
    await _show(tester, host);
    await _paste(tester, _key);
    expect(find.textContaining('did not confirm the key'), findsOneWidget);
    expect(host.requests.where((item) => item.contains('changes')), [
      'POST /v1/providers/changes',
    ]);
    await _paste(tester, _key);
    await _pick(tester, 'a/one');
    expect(host.works, isTrue);
  });

  testWidgets('an unknown change is kept until the owner checks it', (
    tester,
  ) async {
    final host = _Host()
      ..keys.add(_key)
      ..dropSelection = true;
    await _show(tester, host);
    await _pick(tester, 'a/one');
    expect(find.textContaining('did not confirm the change'), findsOneWidget);
    expect(host.selection['source'], 'host');
    final row = find.byKey(const ValueKey(('openrouter-model', 'a/one')));
    expect(tester.widget<ListTile>(row).enabled, isFalse);
    // It survives closing the panel, and the same request is sent again.
    await _show(tester, host..requests.clear());
    await tester.tap(find.text('Check the change'));
    await tester.pumpAndSettle();
    expect(find.text('Converse uses a/one'), findsOneWidget);
    expect(find.textContaining('did not confirm'), findsNothing);
    expect(host.sentSelections, hasLength(2));
    expect(host.sentSelections.first, host.sentSelections.last);
    expect(host.works, isTrue);
  });

  for (final page in [OptionsPage.models, OptionsPage.providers]) {
    testWidgets('the preset is on the ${page.name} page', (tester) async {
      tester.view.physicalSize = const Size(400, 2400);
      tester.view.devicePixelRatio = 1;
      addTearDown(tester.view.reset);
      final host = _Host();
      http.Client factory() => MockClient(host.answer);
      final state = AppState()
        ..client = KinaiyaClient(
          sessionBase: 'http://127.0.0.1:8760',
          agentBase: 'http://127.0.0.1:8761',
          converseBase: 'http://127.0.0.1:8762',
          ownerToken: 'public-preset-${page.name}',
          httpClient: MockClient((_) async => http.Response('Offline', 503)),
          providerClientFactory: factory,
          agentWorkspaceClientFactory: factory,
        );
      final presentation = PresentationController();
      await tester.pumpWidget(
        MaterialApp(
          home: OptionsWorkspace(
            state: state,
            presentation: presentation,
            converseControls: ConverseViewControls(),
            initialPage: page,
            onClose: () {},
          ),
        ),
      );
      await tester.pumpAndSettle();
      expect(
        host.requests.where((item) => item.contains('openrouter')),
        isEmpty,
      );
      await tester.tap(find.text('OpenRouter'));
      await tester.pumpAndSettle();
      expect(find.byKey(const ValueKey('openrouter-privacy')), findsOneWidget);
      await _paste(tester, _key);
      await _pick(tester, 'a/one');
      expect(host.works, isTrue);
      expect((host.selected!['config'] as Map)['model'], 'a/one');
      if (page == OptionsPage.models) {
        // The model card below follows the new selection.
        expect(find.textContaining('Name of a/one'), findsWidgets);
      }
      expect(state.selectedContentScope.name, 'localOnly');
      await tester.pumpWidget(const SizedBox.shrink());
      state.dispose();
      presentation.dispose();
    });
  }
}

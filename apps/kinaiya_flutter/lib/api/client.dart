/// HTTP client for the session, Converse, Agent and commands surfaces.
///
/// All endpoints except /health require `Authorization: Bearer <owner token>`.
/// The token travels in a header only, never in URLs, storage or logs.
/// A [http.Client] can be injected so widget tests use a labeled mock.
library;

import 'dart:async';
import 'dart:convert';

import 'package:http/http.dart' as http;
import 'package:uuid/uuid.dart';

import 'companion_client.dart';
import 'memory_client.dart';
import 'decisions_client.dart';
import 'models.dart';
import 'converse_setup.dart';
import 'agent_workspace.dart';
import 'agent_workspace_client.dart';
import 'workspace_settings_client.dart';
import 'capability_client.dart';
import 'agent_model_client.dart';
import 'agent_model_settings.dart';
import 'agent_runtime_client.dart';
import 'agent_runtime_settings.dart';
import 'core_subsystems_client.dart';
import 'capture_modes_client.dart';
import 'live_stream_client.dart';
import 'journal_wake.dart';
import 'agent_control_client.dart';
import 'library_models.dart';
import 'artifact_client.dart';
import 'provider_client.dart';
import 'tool_permissions_client.dart';
import 'converse_model_client.dart';
import 'stt_model_client.dart';
import 'tts_model_client.dart';
import 'decisions_model_client.dart';
import 'auxiliary_route_client.dart';
import 'context_usage_client.dart';
import '../config/service_root.dart';

const _uuid = Uuid();

String newIdempotencyKey() => _uuid.v4();

class ApiException implements Exception {
  ApiException(this.status, this.message);
  final int status;
  final String message;
  @override
  String toString() => 'ApiException($status): $message';
}

/// Experimental Converse tool calls, as last confirmed by the host.
class ConverseToolSettings {
  const ConverseToolSettings({
    required this.enabled,
    required this.revision,
    required this.modelSupported,
  });
  final bool enabled;
  final int revision;
  final bool modelSupported;

  static ConverseToolSettings fromJson(Map<String, Object?> data) {
    if (data case {
      'contract_version': 1,
      'enabled': final bool enabled,
      'revision': final int revision,
      'model_supported': final bool modelSupported,
    } when revision >= 0) {
      return ConverseToolSettings(
        enabled: enabled,
        revision: revision,
        modelSupported: modelSupported,
      );
    }
    throw const FormatException('Invalid Converse tool settings.');
  }
}

/// Converse SSE stream event.
class ConverseEvent {
  ConverseEvent(this.type, this.raw);
  final String type;
  final Map<String, Object?> raw;

  JournalEntry? get entry {
    final e = raw['entry'];
    if (e is Map) return JournalEntry.fromJson(e.cast<String, Object?>());
    return null;
  }

  String get error => raw['error'] as String? ?? 'Unknown Converse error';

  /// What the person can do about a failed reply. The service sends only an
  /// error name, so nothing from the model or its server is shown here.
  String get failureMessage => switch (error) {
    'OpenRouterConversationTooLong' =>
      'This conversation is too long for the selected OpenRouter model. Start a new conversation or choose a model with a larger context.',
    'OpenRouterKeyRejected' =>
      'OpenRouter rejected the API key. Check the key in Options.',
    'OpenRouterCreditsRequired' =>
      'The OpenRouter account or key has no credit left.',
    'OpenRouterModelUnavailable' =>
      'OpenRouter cannot offer this model. Check the model ID and your OpenRouter privacy settings.',
    'OpenRouterRateLimited' =>
      'OpenRouter is limiting requests to this model. Wait a moment, then try again.',
    'OpenRouterError' =>
      'OpenRouter refused the request. Check the model and its reasoning setting in Options.',
    _ => 'Kinaiya could not reply. Please try again.',
  };
}

class NativeAudioClipAdmission {
  const NativeAudioClipAdmission(this.entry, this.replay);
  final JournalEntry entry;
  final bool replay;
}

/// Clearly labeled mock marker for tests.
bool get isMockApi => _mockLabel != null;
String? _mockLabel;

/// Owner credentials are scoped to the configured service, including on web.
class _NoRedirectClient extends http.BaseClient {
  _NoRedirectClient(this.inner);
  final http.Client inner;
  @override
  Future<http.StreamedResponse> send(http.BaseRequest request) {
    request.followRedirects = false;
    return inner.send(request);
  }

  @override
  void close() => inner.close();
}

class KinaiyaClient {
  KinaiyaClient({
    required String sessionBase,
    required String agentBase,
    required String converseBase,
    String? decisionsBase,
    required String ownerToken,
    http.Client? httpClient,
    http.Client Function()? memoryClientFactory,
    http.Client Function()? companionClientFactory,
    http.Client Function()? sttModelClientFactory,
    http.Client Function()? contextClientFactory,
    http.Client Function()? ttsModelClientFactory,
    http.Client Function()? decisionsClientFactory,
    http.Client Function()? decisionsModelClientFactory,
    http.Client Function()? agentWorkspaceClientFactory,
    http.Client Function()? artifactClientFactory,
    http.Client Function()? providerClientFactory,
    http.Client Function()? agentModelClientFactory,
    http.Client Function()? agentRuntimeClientFactory,
    http.Client Function()? agentControlClientFactory,
    http.Client Function()? coreSubsystemClientFactory,
    http.Client Function()? captureModeClientFactory,
    http.Client Function()? liveStreamClientFactory,
    http.Client Function()? journalWakeClientFactory,
  }) : sessionBase = normalizeServiceRoot(sessionBase),
       agentBase = normalizeServiceRoot(agentBase),
       converseBase = normalizeServiceRoot(converseBase),
       decisionsBase = decisionsBase == null || decisionsBase.trim().isEmpty
           ? null
           : normalizeServiceRoot(decisionsBase),
       _token = ownerToken,
       _http = _NoRedirectClient(httpClient ?? http.Client()),
       _artifactClientFactory =
           artifactClientFactory ??
           (httpClient == null ? http.Client.new : _artifactInjectionRequired),
       _memoryClientFactory = memoryClientFactory ?? http.Client.new,
       _companionClientFactory = companionClientFactory ?? http.Client.new,
       _sttModelClientFactory =
           sttModelClientFactory ??
           (httpClient == null ? http.Client.new : _sttModelInjectionRequired),
       _contextClientFactory =
           contextClientFactory ??
           (httpClient == null ? http.Client.new : _contextInjectionRequired),
       _ttsModelClientFactory =
           ttsModelClientFactory ??
           (httpClient == null ? http.Client.new : _ttsModelInjectionRequired),
       _providerClientFactory =
           providerClientFactory ??
           (httpClient == null ? http.Client.new : _providerInjectionRequired),
       _decisionsClientFactory =
           decisionsClientFactory ??
           (httpClient == null ? http.Client.new : _decisionsInjectionRequired),
       _decisionsModelClientFactory =
           decisionsModelClientFactory ??
           (httpClient == null
               ? http.Client.new
               : _decisionsModelInjectionRequired),
       _agentWorkspaceClientFactory =
           agentWorkspaceClientFactory ??
           (httpClient == null ? http.Client.new : _workspaceInjectionRequired),
       _agentModelClientFactory =
           agentModelClientFactory ??
           (httpClient == null ? http.Client.new : _modelInjectionRequired),
       _agentRuntimeClientFactory =
           agentRuntimeClientFactory ??
           (httpClient == null ? http.Client.new : _runtimeInjectionRequired),
       _agentControlClientFactory =
           agentControlClientFactory ??
           (httpClient == null ? http.Client.new : _controlInjectionRequired),
       _coreSubsystemClientFactory =
           coreSubsystemClientFactory ??
           (httpClient == null
               ? http.Client.new
               : _coreSubsystemInjectionRequired),
       _captureModeClientFactory =
           captureModeClientFactory ??
           (httpClient == null
               ? http.Client.new
               : _captureModeInjectionRequired),
       _liveStreamClientFactory =
           liveStreamClientFactory ??
           (httpClient == null
               ? http.Client.new
               : _liveStreamInjectionRequired),
       _journalWakeClientFactory =
           journalWakeClientFactory ??
           (httpClient == null
               ? http.Client.new
               : _journalWakeInjectionRequired);

  final String sessionBase;
  final String agentBase;
  final String converseBase;
  final String? decisionsBase;
  final String _token;
  final http.Client _http;

  /// Agent recovery identity in RAM; never expose the owner credential.
  /// Converse is independent and changing its URL cannot retire Agent attempts.
  bool sameOwnerBackend(KinaiyaClient other) =>
      agentBase == other.agentBase &&
      sessionBase == other.sessionBase &&
      _token == other._token;

  /// Existing attempts use readback only. An unobserved original request must
  /// never become a fresh launch after a reconnect or changed model consent.
  Future<Object> submitOriginal(
    AgentSubmission request, {
    required bool reconcileOnly,
  }) async {
    if (utf8.encode(jsonEncode(request.body)).length > 65536) {
      throw const FormatException('Agent submission exceeds its request bound');
    }
    final result = await _post(
      agentBase,
      request.command != null
          ? '/v1/commands/execute'
          : reconcileOnly
          ? '/v1/agent/submissions/reconcile'
          : '/v1/agent/tasks',
      request.body,
    );
    if (request.command == null) return request.taskReceipt(result);
    if (result['schema_version'] != schemaVersion ||
        !{
          'ok',
          'error',
          'unknown',
          'unconfirmed',
          'in_progress',
        }.contains(result['status']) ||
        (result['command'] != null && result['command'] != request.command) ||
        (result['status'] == 'ok' &&
            (result['command'] != request.command ||
                !AgentSubmission.validCommandTaskResult(result['result']))) ||
        (result['task_result'] != null &&
            !AgentSubmission.validCommandTaskResult(result['task_result'])) ||
        (result.containsKey('task_rejected_before_submit') &&
            (result['task_rejected_before_submit'] != true ||
                result['status'] != 'error' ||
                result['command'] != request.command ||
                result['task_result'] != null ||
                result['result'] != null ||
                result['error'] is! String ||
                (result['error'] as String).isEmpty ||
                (result['error'] as String).runes.length > 512))) {
      throw const FormatException('Invalid original command receipt');
    }
    return Map<String, Object?>.unmodifiable(result);
  }

  final http.Client Function() _providerClientFactory;
  static http.Client _providerInjectionRequired() =>
      throw StateError('Provider transport requires its own injected factory');
  late final ProviderApi providers = ProviderApi(
    baseUrl: sessionBase,
    ownerToken: _token,
    clientFactory: _providerClientFactory,
  );
  final http.Client Function() _artifactClientFactory;
  static http.Client _artifactInjectionRequired() =>
      throw StateError('Artifact transport requires its own injected factory');
  late final ArtifactApi artifacts = ArtifactApi(
    base: agentBase,
    ownerToken: _token,
    clientFactory: _artifactClientFactory,
  );
  final http.Client Function() _memoryClientFactory;
  final http.Client Function() _companionClientFactory;
  final http.Client Function() _decisionsClientFactory;
  static http.Client _decisionsInjectionRequired() =>
      throw StateError('Decisions transport requires its own injected factory');
  late final DecisionsApi decisionInspections = DecisionsApi(
    base: sessionBase,
    ownerToken: _token,
    clientFactory: _decisionsClientFactory,
  );
  final http.Client Function() _agentWorkspaceClientFactory;
  static http.Client _workspaceInjectionRequired() =>
      throw StateError('Workspace transport requires its own injected factory');
  late final AgentWorkspaceReader _agentWorkspaceReader = AgentWorkspaceReader(
    ownerToken: _token,
    clientFactory: _agentWorkspaceClientFactory,
  );
  final http.Client Function() _agentModelClientFactory;
  static http.Client _modelInjectionRequired() => throw StateError(
    'Model settings transport requires its own injected factory',
  );
  late final AgentModelApi modelSettings = AgentModelApi(
    baseUrl: agentBase,
    ownerToken: _token,
    clientFactory: _agentModelClientFactory,
  );
  late final ToolPermissionsApi toolPermissions = ToolPermissionsApi(
    baseUrl: agentBase,
    sessionBase: sessionBase,
    ownerToken: _token,
    clientFactory: _agentWorkspaceClientFactory,
  );
  late final ConverseModelsApi converseModels = ConverseModelsApi(
    baseUrl: converseBase,
    ownerToken: _token,
    clientFactory: _agentWorkspaceClientFactory,
  );
  final http.Client Function() _sttModelClientFactory;
  final http.Client Function() _contextClientFactory;
  static http.Client _contextInjectionRequired() => throw StateError(
    'Context metadata requires an independent injected transport',
  );
  late final ContextUsageApi agentContext = ContextUsageApi(
    baseUrl: agentBase,
    ownerToken: _token,
    role: 'agent',
    clientFactory: _contextClientFactory,
  );
  late final ContextUsageApi converseContext = ContextUsageApi(
    baseUrl: converseBase,
    ownerToken: _token,
    role: 'converse',
    clientFactory: _contextClientFactory,
  );
  static http.Client _sttModelInjectionRequired() => throw StateError(
    'STT model settings require an independently injected transport',
  );
  late final SttModelsApi sttModels = SttModelsApi(
    baseUrl: converseBase,
    ownerToken: _token,
    clientFactory: _sttModelClientFactory,
  );
  final http.Client Function() _ttsModelClientFactory;
  static http.Client _ttsModelInjectionRequired() => throw StateError(
    'TTS model settings require an independently injected transport',
  );
  late final TtsModelsApi ttsModels = TtsModelsApi(
    baseUrl: converseBase,
    ownerToken: _token,
    clientFactory: _ttsModelClientFactory,
  );
  final http.Client Function() _decisionsModelClientFactory;
  static http.Client _decisionsModelInjectionRequired() => throw StateError(
    'Decisions model transport requires its own injected factory',
  );
  late final DecisionsModelsApi? decisionsModels = decisionsBase == null
      ? null
      : DecisionsModelsApi(
          baseUrl: decisionsBase!,
          ownerToken: _token,
          clientFactory: _decisionsModelClientFactory,
        );
  late final AuxiliaryRoutesApi auxiliaryRoutes = AuxiliaryRoutesApi(
    baseUrl: agentBase,
    ownerToken: _token,
    clientFactory: _agentModelClientFactory,
  );
  late final WorkspaceSettingsApi workspaceSettings = WorkspaceSettingsApi(
    baseUrl: agentBase,
    ownerToken: _token,
    clientFactory: _agentWorkspaceClientFactory,
  );
  late final CapabilityApi capabilities = CapabilityApi(
    baseUrl: agentBase,
    ownerToken: _token,
    clientFactory: _agentWorkspaceClientFactory,
  );

  final http.Client Function() _agentRuntimeClientFactory;
  static http.Client _runtimeInjectionRequired() => throw StateError(
    'Execution settings transport requires its own injected factory',
  );
  late final AgentRuntimeApi runtimeSettings = AgentRuntimeApi(
    baseUrl: agentBase,
    ownerToken: _token,
    clientFactory: _agentRuntimeClientFactory,
  );

  final http.Client Function() _agentControlClientFactory;
  static http.Client _controlInjectionRequired() => throw StateError(
    'Agent mode transport requires its own injected factory',
  );
  late final AgentControlApi agentControl = AgentControlApi(
    baseUrl: sessionBase,
    ownerToken: _token,
    clientFactory: _agentControlClientFactory,
  );

  final http.Client Function() _coreSubsystemClientFactory;
  static http.Client _coreSubsystemInjectionRequired() => throw StateError(
    'Core subsystem transport requires its own injected factory',
  );
  late final CoreSubsystemApi coreSubsystems = CoreSubsystemApi(
    baseUrl: sessionBase,
    ownerToken: _token,
    clientFactory: _coreSubsystemClientFactory,
  );

  final http.Client Function() _captureModeClientFactory;
  static http.Client _captureModeInjectionRequired() => throw StateError(
    'Capture Mode settings require an independently injected transport',
  );
  late final CaptureModeApi captureModes = CaptureModeApi(
    baseUrl: converseBase,
    ownerToken: _token,
    clientFactory: _captureModeClientFactory,
  );

  final http.Client Function() _liveStreamClientFactory;
  final http.Client Function() _journalWakeClientFactory;
  bool _closed = false;
  static http.Client _journalWakeInjectionRequired() => throw StateError(
    'Live updates require an independently injected transport',
  );
  JournalWakeApi openJournalWake() {
    if (_closed) throw StateError('Original client is closed');
    return JournalWakeApi(
      baseUrl: sessionBase,
      ownerToken: _token,
      clientFactory: _journalWakeClientFactory,
    );
  }

  static http.Client _liveStreamInjectionRequired() => throw StateError(
    'Adaptive Live requires an independently injected transport',
  );
  late final LiveStreamApi liveStreams = LiveStreamApi(
    baseUrl: converseBase,
    ownerToken: _token,
    clientFactory: _liveStreamClientFactory,
  );

  Future<ConverseSetup> converseSetup() async =>
      ConverseSetup.fromJson(await _get(converseBase, '/v1/converse/setup'));

  /// Independent per-request transport; never shares generation/voice ownership.
  late final MemoryApi memory = MemoryApi(
    sessionBase: sessionBase,
    converseBase: converseBase,
    ownerToken: _token,
    clientFactory: _memoryClientFactory,
  );

  /// Independent per-request owner companion transport.
  late final OwnerCompanionApi companion = OwnerCompanionApi(
    sessionBase: sessionBase,
    ownerToken: _token,
    clientFactory: _companionClientFactory,
  );

  /// Test constructor wrapping a mock transport; always labeled.
  KinaiyaClient.mock({
    required String sessionBase,
    required String agentBase,
    required String converseBase,
    String? decisionsBase,
    required http.Client mockTransport,
    String label = 'mock',
    http.Client Function()? memoryClientFactory,
    http.Client Function()? companionClientFactory,
    http.Client Function()? sttModelClientFactory,
    http.Client Function()? contextClientFactory,
    http.Client Function()? ttsModelClientFactory,
    http.Client Function()? decisionsClientFactory,
    http.Client Function()? decisionsModelClientFactory,
    http.Client Function()? agentWorkspaceClientFactory,
    http.Client Function()? artifactClientFactory,
    http.Client Function()? providerClientFactory,
    http.Client Function()? agentModelClientFactory,
    http.Client Function()? agentRuntimeClientFactory,
    http.Client Function()? agentControlClientFactory,
    http.Client Function()? coreSubsystemClientFactory,
    http.Client Function()? captureModeClientFactory,
    http.Client Function()? liveStreamClientFactory,
    http.Client Function()? journalWakeClientFactory,
  }) : sessionBase = normalizeServiceRoot(sessionBase),
       agentBase = normalizeServiceRoot(agentBase),
       converseBase = normalizeServiceRoot(converseBase),
       decisionsBase = decisionsBase == null || decisionsBase.trim().isEmpty
           ? null
           : normalizeServiceRoot(decisionsBase),
       _token = 'mock-token-not-a-credential',
       _http = _NoRedirectClient(mockTransport),
       _artifactClientFactory =
           artifactClientFactory ?? _artifactInjectionRequired,
       _memoryClientFactory = memoryClientFactory ?? http.Client.new,
       _companionClientFactory = companionClientFactory ?? http.Client.new,
       _sttModelClientFactory =
           sttModelClientFactory ?? _sttModelInjectionRequired,
       _contextClientFactory =
           contextClientFactory ?? _contextInjectionRequired,
       _ttsModelClientFactory =
           ttsModelClientFactory ?? _ttsModelInjectionRequired,
       _providerClientFactory =
           providerClientFactory ?? _providerInjectionRequired,
       _decisionsClientFactory =
           decisionsClientFactory ?? _decisionsInjectionRequired,
       _decisionsModelClientFactory =
           decisionsModelClientFactory ?? _decisionsModelInjectionRequired,
       _agentWorkspaceClientFactory =
           agentWorkspaceClientFactory ?? _workspaceInjectionRequired,
       _agentModelClientFactory =
           agentModelClientFactory ?? _modelInjectionRequired,
       _agentRuntimeClientFactory =
           agentRuntimeClientFactory ?? _runtimeInjectionRequired,
       _agentControlClientFactory =
           agentControlClientFactory ?? _controlInjectionRequired,
       _coreSubsystemClientFactory =
           coreSubsystemClientFactory ?? _coreSubsystemInjectionRequired,
       _captureModeClientFactory =
           captureModeClientFactory ?? _captureModeInjectionRequired,
       _liveStreamClientFactory =
           liveStreamClientFactory ?? _liveStreamInjectionRequired,
       _journalWakeClientFactory =
           journalWakeClientFactory ?? _journalWakeInjectionRequired {
    _mockLabel = label;
  }

  Map<String, String> get _auth => <String, String>{
    'Authorization': 'Bearer $_token',
    'Content-Type': 'application/json',
  };

  Future<Map<String, Object?>> _post(
    String base,
    String path,
    Map<String, Object?> body, {
    bool auth = true,
  }) async {
    final res = await _http.post(
      Uri.parse('$base$path'),
      headers: auth ? _auth : {'Content-Type': 'application/json'},
      body: jsonEncode(body),
    );
    return _decode(res);
  }

  Future<Map<String, Object?>> _get(
    String base,
    String path, {
    Map<String, String>? query,
    bool auth = true,
  }) async {
    var uri = Uri.parse('$base$path');
    if (query != null) uri = uri.replace(queryParameters: query);
    final res = await _http.get(uri, headers: auth ? _auth : null);
    return _decode(res);
  }

  Map<String, Object?> _decode(http.Response res) {
    if (res.statusCode >= 300) {
      throw ApiException(res.statusCode, _detail(res.body));
    }
    final v = jsonDecode(res.body);
    if (v is Map) return v.cast<String, Object?>();
    return <String, Object?>{'value': v};
  }

  static String _detail(String body) {
    try {
      final v = jsonDecode(body);
      if (v is Map && v['detail'] != null) return '${v['detail']}';
    } catch (_) {}
    return body.length > 300 ? body.substring(0, 300) : body;
  }

  // -- session service --------------------------------------------------

  Future<Map<String, Object?>> agentOptions() async =>
      (await _agentWorkspaceReader.get(agentBase, '/v1/agent/options') as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> agentModelSelection(String? harness) async =>
      (await _agentWorkspaceReader.get(
                agentBase,
                '/v1/agent/options/model-selection',
                query: {if (harness != null) 'harness_version': harness},
              )
              as Map)
          .cast<String, Object?>();

  Future<Map<String, Object?>> saveAgentModels(
    Map<String, Object?> body,
  ) async =>
      (await modelSettings.change(AgentModelChange.fromJson(body)).result).json;

  Future<Map<String, Object?>> lookupAgentModels(
    Map<String, Object?> body,
  ) async =>
      (await modelSettings.lookup(AgentModelChange.fromJson(body)).result).json;

  Future<Map<String, Object?>> saveAgentRuntimeSettings(
    Map<String, Object?> body,
  ) async =>
      (await runtimeSettings.change(AgentRuntimeChange.fromJson(body)).result)
          .json;

  Future<Map<String, Object?>> lookupAgentRuntimeSettings(
    Map<String, Object?> body,
  ) async =>
      (await runtimeSettings.lookup(AgentRuntimeChange.fromJson(body)).result)
          .json;

  Future<Map<String, Object?>> agentRuntimeSettingsReceipt(String key) async =>
      runtimeSettings.legacyReceipt(key).result;

  Future<Map<String, Object?>> agentTargetHealth(String? harness) async {
    try {
      final result = await agentModelSelection(harness);
      if (result['schema_version'] != '1.0' ||
          (harness != null && result['harness_version'] != harness)) {
        throw const FormatException('Agent model selection identity changed');
      }
      return result;
    } on WorkspaceReadFailure catch (error) {
      if (error.status != 404) rethrow;
      return agentHealth();
    }
  }

  Future<Map<String, Object?>> agentModelReceipt(String key) async =>
      modelSettings.legacyReceipt(key).result;

  Future<AgentHarnessPage> agentHarnesses({String? after}) async =>
      AgentHarnessPage.fromJson(
        await _agentWorkspaceReader.get(
          agentBase,
          '/v1/agent/harnesses',
          query: {'limit': '50', if (after != null) 'after': after},
        ),
      );

  Future<GeneratedOutputPage> generatedOutputs({
    required String kind,
    int after = 0,
  }) async => GeneratedOutputPage.fromJson(
    await _agentWorkspaceReader.get(
      agentBase,
      '/v1/agent/library',
      query: {'kind': kind, 'after': '$after'},
    ),
    kind: kind,
    after: after,
  );

  Future<AgentProjectPage> projects({String? after}) async =>
      AgentProjectPage.fromJson(
        await _agentWorkspaceReader.get(
          agentBase,
          '/v1/agent/projects',
          query: {if (after != null) 'after': after},
        ),
      );

  Future<Map<String, Object?>> changeProject(Map<String, Object?> body) =>
      _post(
        agentBase,
        '/v1/agent/projects',
        body,
      ).timeout(const Duration(seconds: 8));

  Future<Map<String, Object?>> projectReceipt(String key) async =>
      (await _agentWorkspaceReader.get(
                agentBase,
                '/v1/agent/projects/changes/${Uri.encodeComponent(key)}',
              )
              as Map)
          .cast<String, Object?>();

  Future<SessionInfo> createAgentSession(
    String harnessVersion, {
    String name = '',
  }) async => workspaceSession(
    await _post(agentBase, '/v1/agent/sessions', {
      'schema_version': schemaVersion,
      'harness_version': harnessVersion,
      'name': name,
    }).timeout(const Duration(seconds: 10)),
  );

  Future<AgentSessionPage> agentSessions({
    required String harnessVersion,
    String? after,
  }) async => AgentSessionPage.fromJson(
    await _agentWorkspaceReader.get(
      sessionBase,
      '/v1/sessions/page',
      query: {
        'channel': 'agent',
        'harness_version': harnessVersion,
        'limit': '20',
        if (after != null) 'after': after,
      },
    ),
  );

  Future<SessionInfo> agentWorkspaceSession(String id) async =>
      workspaceSession(
        await _agentWorkspaceReader.get(
          sessionBase,
          '/v1/sessions/${Uri.encodeComponent(id)}',
        ),
      );

  Future<List<JournalEntry>> agentWorkspaceHistory({
    required String sessionId,
    int after = 0,
  }) async {
    final raw = await _agentWorkspaceReader.get(
      sessionBase,
      '/v1/transcript',
      query: {'session_id': sessionId, 'after': '$after', 'limit': '200'},
    );
    final rows = raw is List
        ? raw
        : raw is Map
        ? raw['entries']
        : null;
    if (rows is! List || rows.length > 200) {
      throw const FormatException('Invalid workspace history page');
    }
    return rows.map((row) {
      final entry = workspaceObject(row);
      for (final key in ['sequence', 'epoch']) {
        final n = entry[key];
        if (n is! int || n < 1 || n > 9007199254740991) {
          throw const FormatException('Invalid workspace history counter');
        }
      }
      return JournalEntry.fromJson(entry);
    }).toList();
  }

  Future<SessionInfo> createSession(String channel, {String name = ''}) async {
    final json = await _post(sessionBase, '/v1/sessions', <String, Object?>{
      'schema_version': schemaVersion,
      'channel': channel,
      'name': name,
    });
    return SessionInfo.fromJson(json);
  }

  Future<List<SessionInfo>> listSessions() async {
    final uri = Uri.parse('$sessionBase/v1/sessions');
    final res = await _http.get(uri, headers: _auth);
    if (res.statusCode >= 300) {
      throw ApiException(res.statusCode, _detail(res.body));
    }
    final v = jsonDecode(res.body);
    if (v is List) {
      return v
          .map((e) => SessionInfo.fromJson((e as Map).cast<String, Object?>()))
          .toList();
    }
    return const [];
  }

  Future<SessionInfo> getSession(String id) async {
    return SessionInfo.fromJson(
      await _get(sessionBase, '/v1/sessions/${Uri.encodeComponent(id)}'),
    );
  }

  Future<List<JournalEntry>> transcript({
    required String sessionId,
    int after = 0,
    int limit = 200,
  }) async {
    final uri = Uri.parse('$sessionBase/v1/transcript').replace(
      queryParameters: {
        'session_id': sessionId,
        'after': '$after',
        'limit': '${limit.clamp(1, 200)}',
      },
    );
    final res = await _http.get(uri, headers: _auth);
    if (res.statusCode >= 300) {
      throw ApiException(res.statusCode, _detail(res.body));
    }
    final v = jsonDecode(res.body);
    final list = v is List ? v : (v is Map ? v['entries'] : null);
    if (list is List) {
      return list
          .map((e) => JournalEntry.fromJson((e as Map).cast<String, Object?>()))
          .toList();
    }
    return const [];
  }

  /// Read-only native causal references. These never replay dialogue or work.
  Future<JournalEntry> handoffEntry(
    String eventId, {
    bool resolve = false,
  }) async => JournalEntry.fromJson(
    await _get(
      sessionBase,
      '/v1/transcript/entries/${Uri.encodeComponent(eventId)}${resolve ? '?resolve=true' : ''}',
    ),
  );

  Future<JournalEntry?> handoffLatestWindow({
    required String sessionId,
    required int epoch,
    required String utteranceId,
  }) async {
    final uri = Uri.parse('$sessionBase/v1/transcript/windows/latest').replace(
      queryParameters: {
        'session_id': sessionId,
        'epoch': '$epoch',
        'utterance_id': utteranceId,
      },
    );
    final res = await _http.get(uri, headers: _auth);
    if (res.statusCode >= 300) {
      throw ApiException(res.statusCode, _detail(res.body));
    }
    final data = jsonDecode(res.body);
    return data == null
        ? null
        : JournalEntry.fromJson((data as Map).cast<String, Object?>());
  }

  Future<List<JournalEntry>> handoffDecisions({
    required String sessionId,
    required String threadId,
    required int after,
  }) async {
    final uri = Uri.parse('$sessionBase/v1/transcript').replace(
      queryParameters: {
        'session_id': sessionId,
        'thread_id': threadId,
        'after': '$after',
        'limit': '200',
        'kinds': 'routing.decided',
      },
    );
    final res = await _http.get(uri, headers: _auth);
    if (res.statusCode >= 300) {
      throw ApiException(res.statusCode, _detail(res.body));
    }
    final data = jsonDecode(res.body);
    if (data is! List || data.length > 200) {
      throw const FormatException('Invalid native decision page.');
    }
    return data
        .map(
          (entry) =>
              JournalEntry.fromJson((entry as Map).cast<String, Object?>()),
        )
        .toList();
  }

  Future<List<JournalEntry>> recent({
    required String sessionId,
    int limit = 100,
  }) async {
    final uri = Uri.parse('$sessionBase/v1/transcript/recent').replace(
      queryParameters: {
        'session_id': sessionId,
        'limit': '${limit.clamp(1, 200)}',
      },
    );
    final res = await _http.get(uri, headers: _auth);
    if (res.statusCode >= 300) {
      throw ApiException(res.statusCode, _detail(res.body));
    }
    final v = jsonDecode(res.body);
    final list = v is List ? v : (v is Map ? v['entries'] : null);
    if (list is List) {
      return list
          .map((e) => JournalEntry.fromJson((e as Map).cast<String, Object?>()))
          .toList();
    }
    return const [];
  }

  Future<PendingApprovalPage?> pendingApprovals({String? after}) async {
    try {
      return PendingApprovalPage.fromJson(
        await _get(
          agentBase,
          '/v1/approvals',
          query: {if (after != null) 'after': after},
        ),
      );
    } on ApiException catch (error) {
      if (error.status == 404) return null;
      rethrow;
    }
  }

  // -- Converse ----------------------------------------------------------

  Stream<ConverseEvent> streamTurn({
    required String sessionId,
    required String threadId,
    required int epoch,
    required String text,
    required String idempotencyKey,
    String inputMode = 'text',
    ContentScope contentScope = ContentScope.localOnly,
  }) async* {
    final req = http.Request(
      'POST',
      Uri.parse('$converseBase/v1/converse/turns/stream'),
    );
    req.headers.addAll(_auth);
    req.body = jsonEncode(<String, Object?>{
      'schema_version': schemaVersion,
      'session_id': sessionId,
      'thread_id': threadId,
      'epoch': epoch,
      'text': text,
      'input_mode': inputMode,
      'content_scope': contentScope.wireValue,
      'idempotency_key': idempotencyKey,
    });
    final streamed = await _http.send(req);
    if (streamed.statusCode >= 300) {
      final body = await streamed.stream.bytesToString();
      throw ApiException(streamed.statusCode, _detail(body));
    }
    var buffer = '';
    await for (final chunk in streamed.stream.transform(utf8.decoder)) {
      buffer += chunk;
      var idx = buffer.indexOf('\n\n');
      while (idx >= 0) {
        final frame = buffer.substring(0, idx);
        buffer = buffer.substring(idx + 2);
        for (final line in frame.split('\n')) {
          final t = line.trim();
          if (t.startsWith('data:')) {
            final payload =
                jsonDecode(t.substring(5).trim()) as Map<String, Object?>? ??
                const {};
            yield ConverseEvent(
              payload['type'] as String? ?? 'unknown',
              payload.cast<String, Object?>(),
            );
          }
        }
        idx = buffer.indexOf('\n\n');
      }
    }
  }

  Future<void> interruptSpeech(
    String sessionId, {
    int? expectedGeneration,
  }) async {
    await _post(converseBase, '/v1/converse/interrupt', {
      'session_id': sessionId,
      if (expectedGeneration != null) 'expected_generation': expectedGeneration,
    });
  }

  Future<void> reportDelivery({
    required String eventId,
    required int generationEpoch,
    required String chunkId,
    required String status,
    double playedSeconds = 0,
  }) async {
    await _post(converseBase, '/v1/converse/delivery', <String, Object?>{
      'schema_version': schemaVersion,
      'event_id': eventId,
      'generation_epoch': generationEpoch,
      'chunk_id': chunkId,
      'status': status,
      'played_seconds': playedSeconds,
    });
  }

  Future<Map<String, Object?>> setConverseEnabled(bool enabled) =>
      _post(converseBase, '/v1/converse/enabled', {'enabled': enabled});

  Future<ConverseToolSettings> converseTools() async =>
      ConverseToolSettings.fromJson(
        await _get(converseBase, '/v1/converse/options/tools'),
      );

  Future<ConverseToolSettings> setConverseTools(
    bool enabled,
    int expectedRevision,
  ) async => ConverseToolSettings.fromJson(
    await _post(converseBase, '/v1/converse/options/tools', {
      'enabled': enabled,
      'expected_revision': expectedRevision,
    }),
  );

  Future<Map<String, Object?>> converseHealth() =>
      _get(converseBase, '/health', auth: false);

  Future<Map<String, Object?>> transcribe(
    List<int> bytes,
    String filename, {
    ContentScope contentScope = ContentScope.localOnly,
  }) async {
    final req = http.MultipartRequest(
      'POST',
      Uri.parse('$converseBase/v1/converse/transcribe'),
    );
    req.headers['Authorization'] = 'Bearer $_token';
    req.fields['content_scope'] = contentScope.wireValue;
    req.files.add(
      http.MultipartFile.fromBytes('file', bytes, filename: filename),
    );
    final streamed = await _http.send(req);
    final body = await streamed.stream.bytesToString();
    if (streamed.statusCode >= 300) {
      throw ApiException(streamed.statusCode, _detail(body));
    }
    return (jsonDecode(body) as Map).cast<String, Object?>();
  }

  Future<Map<String, Object?>> transcribeWindow(Map<String, Object?> window) =>
      _post(converseBase, '/v1/converse/audio/windows', window);

  /// One explicit recording submission. Never retries or falls back to text.
  Future<NativeAudioClipAdmission> submitNativeAudioClip({
    required SessionInfo session,
    required String utteranceId,
    required String requestId,
    required List<int> wav,
    required ContentScope contentScope,
  }) async {
    final result =
        await _post(converseBase, '/v1/converse/native-audio/clips', {
          'session_id': session.sessionId,
          'thread_id': session.threadId,
          'epoch': session.epoch,
          'utterance_id': utteranceId,
          'request_id': requestId,
          'content_scope': contentScope.wireValue,
          'audio_base64': base64Encode(wav),
        });
    final entry = result['entry'];
    if (result.length != 2 ||
        result['replay'] is! bool ||
        entry is! Map<String, Object?>) {
      throw ApiException(502, 'Native audio clip admission was not confirmed.');
    }
    if (entry['epoch'] is! int ||
        entry['sequence'] is! int ||
        entry['epoch'] != session.epoch ||
        (entry['sequence'] as int) < 1 ||
        entry['session_id'] != session.sessionId ||
        entry['thread_id'] != session.threadId ||
        entry['kind'] != 'conversation.window' ||
        entry['origin'] != 'authenticated-user' ||
        entry['event_id'] is! String ||
        (entry['event_id'] as String).isEmpty) {
      throw ApiException(502, 'Native audio clip admission was not confirmed.');
    }
    return NativeAudioClipAdmission(
      JournalEntry.fromJson(entry),
      result['replay'] as bool,
    );
  }

  Stream<Map<String, Object?>> speech({
    required String eventId,
    required int generationEpoch,
  }) async* {
    final req = http.Request(
      'POST',
      Uri.parse('$converseBase/v1/converse/speech'),
    );
    req.headers.addAll(_auth);
    req.body = jsonEncode({
      'event_id': eventId,
      'generation_epoch': generationEpoch,
    });
    final streamed = await _http.send(req);
    if (streamed.statusCode >= 300) {
      final body = await streamed.stream.bytesToString();
      throw ApiException(streamed.statusCode, _detail(body));
    }
    await for (final line
        in streamed.stream
            .transform(utf8.decoder)
            .transform(const LineSplitter())) {
      final t = line.trim();
      if (t.isEmpty) continue;
      yield (jsonDecode(t) as Map).cast<String, Object?>();
    }
  }

  // -- Agent --------------------------------------------------------------

  Future<AgentTask> createTask({
    required String sessionId,
    required String threadId,
    required int epoch,
    required String objective,
    required String idempotencyKey,
    ContentScope contentScope = ContentScope.localOnly,
  }) async {
    final json = await _post(agentBase, '/v1/agent/tasks', <String, Object?>{
      'schema_version': schemaVersion,
      'session_id': sessionId,
      'thread_id': threadId,
      'epoch': epoch,
      'objective': objective,
      'content_scope': contentScope.wireValue,
      'idempotency_key': idempotencyKey,
    });
    return AgentTask.fromJson(json);
  }

  Future<List<AgentTask>> listTasks() async {
    final uri = Uri.parse('$agentBase/v1/agent/tasks');
    final res = await _http.get(uri, headers: _auth);
    if (res.statusCode >= 300) {
      throw ApiException(res.statusCode, _detail(res.body));
    }
    final v = jsonDecode(res.body);
    if (v is List) {
      return v
          .map((e) => AgentTask.fromJson((e as Map).cast<String, Object?>()))
          .toList();
    }
    return const [];
  }

  Future<AgentTask> getTask(String id) async {
    return AgentTask.fromJson(await _get(agentBase, '/v1/agent/tasks/$id'));
  }

  Future<AgentTask> steerTask({
    required String taskId,
    required String instruction,
    ContentScope contentScope = ContentScope.localOnly,
    required int expectedObjectiveRevision,
    required String idempotencyKey,
  }) async {
    final json = await _post(
      agentBase,
      '/v1/agent/tasks/$taskId/steer',
      <String, Object?>{
        'schema_version': schemaVersion,
        'instruction': instruction,
        'content_scope': contentScope.wireValue,
        'expected_objective_revision': expectedObjectiveRevision,
        'idempotency_key': idempotencyKey,
        'source_event_ids': <String>[],
      },
    );
    return AgentTask.fromJson(json);
  }

  Future<AgentTask> interruptTask({
    required String taskId,
    required int expectedObjectiveRevision,
    required String idempotencyKey,
    String reason = 'User requested cancellation',
  }) async {
    final json = await _post(
      agentBase,
      '/v1/agent/tasks/$taskId/interrupt',
      <String, Object?>{
        'schema_version': schemaVersion,
        'expected_objective_revision': expectedObjectiveRevision,
        'idempotency_key': idempotencyKey,
        'reason': reason,
      },
    );
    return AgentTask.fromJson(json);
  }

  Future<void> resolveApproval({
    required String approvalId,
    required bool approved,
    required String actionDigest,
    required int objectiveRevision,
  }) async {
    await _post(
      agentBase,
      '/v1/approvals/$approvalId/resolve',
      <String, Object?>{
        'schema_version': schemaVersion,
        'approved': approved,
        'action_digest': actionDigest,
        'objective_revision': objectiveRevision,
      },
    );
  }

  Future<ApprovalReissueReceipt> reissueApproval(
    ApprovalReissueAttempt attempt,
  ) async {
    final receipt = ApprovalReissueReceipt.fromJson(
      await _post(
        agentBase,
        '/v1/approvals/${Uri.encodeComponent(attempt.approval.approvalId)}/reissue',
        attempt.body,
      ),
    );
    if (!receipt.matches(attempt.approval)) {
      throw const FormatException(
        'Approval renewal confirmation does not match',
      );
    }
    return receipt;
  }

  Future<Map<String, Object?>> agentCapabilities() =>
      _get(agentBase, '/v1/agents/capabilities');

  Future<Map<String, Object?>> agentHealth() =>
      _get(agentBase, '/health', auth: false);

  Future<Map<String, Object?>> resourceStatus() =>
      _get(agentBase, '/v1/resources');

  Future<Map<String, Object?>> mcpManagement() =>
      _get(agentBase, '/v1/mcp/management');

  Future<Map<String, Object?>> controlMcp(Map<String, Object?> body) => _post(
    agentBase,
    '/v1/mcp/control',
    body,
  ).timeout(const Duration(seconds: 140));

  // -- Agent-only command registry (Lead-owned; absence is honest) ---------

  /// Returns null when the endpoint is unavailable; never fakes execution.
  Future<List<CommandDef>?> fetchCommands() async {
    for (final base in <String>[agentBase, sessionBase]) {
      try {
        final json = await _get(base, '/v1/commands');
        final list = json['commands'];
        if (list is List) {
          return list
              .map(
                (e) => CommandDef.fromJson((e as Map).cast<String, Object?>()),
              )
              .toList();
        }
        return const [];
      } on ApiException catch (e) {
        if (e.status == 404) continue;
        rethrow;
      }
    }
    return null;
  }

  Future<Map<String, Object?>?> executeCommand({
    required String sessionId,
    required String threadId,
    required int epoch,
    required String input,
    ContentScope contentScope = ContentScope.localOnly,
    required String idempotencyKey,
  }) async {
    for (final base in <String>[agentBase, sessionBase]) {
      try {
        return await _post(base, '/v1/commands/execute', <String, Object?>{
          'schema_version': schemaVersion,
          'session_id': sessionId,
          'thread_id': threadId,
          'epoch': epoch,
          'input': input,
          'content_scope': contentScope.wireValue,
          'idempotency_key': idempotencyKey,
        });
      } on ApiException catch (e) {
        if (e.status == 404) continue;
        rethrow;
      }
    }
    return null;
  }

  void close() {
    _closed = true;
    try {
      _http.close();
    } finally {
      unawaited(memory.close());
      unawaited(companion.close());
      unawaited(providers.close());
      decisionInspections.close();
      unawaited(_agentWorkspaceReader.close());
      unawaited(modelSettings.close());
      unawaited(toolPermissions.close());
      unawaited(converseModels.close());
      unawaited(sttModels.close());
      unawaited(agentContext.close());
      unawaited(converseContext.close());
      unawaited(ttsModels.close());
      final classifier = decisionsModels;
      if (classifier != null) unawaited(classifier.close());
      unawaited(auxiliaryRoutes.close());
      unawaited(workspaceSettings.close());
      unawaited(capabilities.close());
      unawaited(runtimeSettings.close());
      unawaited(agentControl.close());
      unawaited(coreSubsystems.close());
      unawaited(captureModes.close());
      unawaited(liveStreams.close());
      artifacts.close();
    }
  }
}

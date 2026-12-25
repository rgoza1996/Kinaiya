/// Shared application state: connection, sessions, drafts, history.
///
/// Drafts and history survive view changes and same-backend reconnects
/// (same endpoints and owner credential, compared in memory only). A
/// different backend starts isolated: no sessions, tasks, approvals,
/// drafts or history are reused. The command registry is connection-scoped
/// and invalidated on every (re)connect until reloaded. The
/// owner Bearer [REDACTED] stays in memory only. Audio staleness is guarded by a
/// local turn nonce plus the server generation epoch; Agent work is never
/// cancelled by speech interruption.
library;

import 'dart:async';

import 'package:flutter/foundation.dart';

import '../api/client.dart';
import '../api/agent_activity.dart';
import '../api/models.dart';
import '../api/decisions_model_settings.dart';
import '../api/agent_workspace.dart';
import '../api/artifact_client.dart';
import '../artifacts/models.dart';
import '../artifacts/media.dart';
import '../config/connection.dart';
import '../config/credential_picker.dart';
import '../config/device_pairing.dart';
import 'converse_handoff.dart';
import 'native_audio_clip.dart';

part 'agent_workspace_state.dart';
part 'artifact_state.dart';

enum AppView { character, agent }

enum LocalHostSignInState { idle, connecting, connected, unavailable }

class ChatMsg {
  ChatMsg({
    required this.role,
    required this.text,
    this.eventId,
    this.grounded,
    this.note,
    this.utteranceId,
    this.windowIndex = -1,
    this.windowRevision = 0,
    this.toolActivity,
  });
  final String role; // 'user' | 'kinaiya' | 'system'
  final String text;
  final String? eventId;
  final bool? grounded;
  final String? note;
  final String? utteranceId;
  final int windowIndex;
  final int windowRevision;
  final AgentToolActivity? toolActivity;
}

class AppState extends ChangeNotifier {
  AppState({
    DateTime Function()? artifactNow,
    this.localSignInExchange,
    this.devicePairing,
  }) : _artifactNow = artifactNow ?? DateTime.now;
  final DateTime Function() _artifactNow;
  KinaiyaClient Function(ConnectionProfile profile)? clientFactory;
  LocalSignInExchange? localSignInExchange;

  /// Lets this device stay signed in and pair others. Null when unsupported.
  final DevicePairing? devicePairing;
  bool get usesPairingCode => devicePairing?.acceptsCode ?? false;

  /// Outcome of remembering or signing out this device, when it needs saying.
  String? deviceNotice;
  Timer? _sessionRenewal;
  LocalHostSignInState localSignInState = LocalHostSignInState.idle;
  String? localSignInError;
  bool localRecoveryNeedsProof = false;
  int _localSignInRequest = 0;
  BackendProfile _preferredBackendProfile = BackendProfile.clean;

  ConnectionProfile? connection;
  KinaiyaClient? client;
  String? connectionError;
  bool connected = false;
  bool agentOnline = false;
  bool converseOnline = false;

  bool get isTrustedLocalFirstRun =>
      localSignInExchange != null ||
      localSignInState != LocalHostSignInState.idle;

  bool get isAgentOnlyConnected =>
      connected && sessionAuthenticated && agentOnline && !converseOnline;

  String get hostRoleStatusSummary {
    if (!sessionAuthenticated) {
      return 'Host session not authenticated';
    }
    if (!agentOnline && !converseOnline) {
      return 'Agent host unreachable';
    }
    if (agentOnline && !converseOnline) {
      return 'Connected (Agent-only) · Converse optional / not enabled';
    }
    if (!agentOnline && converseOnline) {
      return 'Agent host unreachable · Converse reachable';
    }
    return 'Connected · Agent reachable · Converse reachable';
  }

  /// Independent owner-only classifier metadata. No readiness grant.
  DecisionsModelsSnapshot? decisionsModelOptions;
  String decisionsModelOptionsStatus = 'Decisions URL is not configured.';
  bool decisionsModelOptionsLoading = false;
  int _decisionsModelOptionsRead = 0;

  /// Owner session authentication, distinct from inference availability.
  /// True once listSessions succeeds for the live generation; deterministic
  /// owner controls (status/stop/help/permissions/approval/recovery) use
  /// this, not inference consent.
  bool sessionAuthenticated = false;

  /// Per-role positive verification plus disclosure consent. Each role fails
  /// closed on missing/malformed/unavailable/unconsented provider metadata
  /// while the other authorized role stays useful.
  bool agentInferenceAllowed = false;
  bool converseInferenceAllowed = false;

  /// Last verified provider metadata per role (generation-bound). Null when
  /// the role has no verified metadata for the live connection.
  Map<String, Object?>? agentProvider;
  Map<String, Object?>? converseProvider;
  bool streamingWindows = false;
  NativeAudioSupport nativeAudio = const NativeAudioSupport.unknown();
  int nativeAudioSourceGeneration = 0;

  void _setNativeAudioSupport(
    NativeAudioSupport next, {
    bool stopCurrent = true,
  }) {
    if (nativeAudio.sameAs(next)) return;
    final stop = stopCurrent && nativeAudio.configured && nativeAudio.available;
    nativeAudio = next;
    nativeAudioSourceGeneration++;
    if (stop) _resourceStops.add(nativeAudioSourceGeneration);
  }

  bool _trustedInjection = false;
  int _connectionGeneration = 0;
  int _agentInferenceRead = 0;
  int _converseInferenceRead = 0;

  /// Live connection epoch. Views capture this before an await and drop
  /// late completions when it changes (reconnect/disconnect/dispose).
  int get connectionGeneration => _connectionGeneration;

  /// True while [generation]/[api] still describe the live connection.
  /// Late read completions must not replace current state when false.
  /// Already-sent requests cannot be recalled; their late cleanup must
  /// stay attributable to this original generation instead.
  bool ownsConnection(int generation, KinaiyaClient? api) =>
      generation == _connectionGeneration && identical(api, client);

  Timer? _noticesPoll;
  bool _pollingNotices = false;
  int _noticeCursor = 0;
  String? _noticeSession;
  final Set<String> _seenNotices = {};
  final _handoffs = ConverseHandoffTracker();
  final Map<String, int> _handoffDecisionCursors = {};
  int _handoffRecoveryOffset = 0;
  final _noticeEvents = StreamController<JournalEntry>.broadcast();
  Stream<JournalEntry> get outcomeNotices => _noticeEvents.stream;
  final _windowEvents = StreamController<JournalEntry>.broadcast();
  Stream<JournalEntry> get windowEvents => _windowEvents.stream;
  final _resourceStops = StreamController<int>.broadcast();
  Stream<int> get resourceStops => _resourceStops.stream;
  Timer? _resourcesPoll;
  bool _pollingResources = false;
  bool? resourcesConfigured;
  bool? resourceConverseDesired;
  bool resourceStatusStale = false;
  String resourcePhase = '';
  String? _resourceController;
  int _resourceRevision = -1;
  int? _resourceOwnerRevision;

  AppView view = AppView.character;

  SessionInfo? converseSession;
  Future<SessionInfo>? _newConverseSession;
  int _converseSessionSelection = 0;
  bool get converseSessionCreating => _newConverseSession != null;
  SessionInfo? agentSession;
  final _agentWorkspace = _AgentWorkspaceData();
  final _artifacts = _ArtifactData();

  final List<ChatMsg> converseHistory = [];
  final List<ChatMsg> agentHistory = [];
  String _converseDraft = '';
  String _agentDraft = '';
  int _agentDraftRevision = 0;
  ContentScope _converseDraftScope = ContentScope.localOnly;
  ContentScope _agentDraftScope = ContentScope.localOnly;
  String get converseDraft => _converseDraft;
  String get agentDraft => _agentDraft;
  int get agentDraftRevision => _agentDraftRevision;

  /// Acknowledgment can clear only the unchanged originating draft.
  bool acknowledgeAgentSubmission({
    required int revision,
    required String text,
    required ContentScope scope,
    required String notice,
  }) {
    final clear =
        _agentDraftRevision == revision &&
        _agentDraft.trim() == text &&
        _agentDraftScope == scope;
    agentNotice = notice;
    if (clear) {
      _agentDraftRevision++;
      _agentDraft = '';
      _agentDraftScope = ContentScope.localOnly;
    }
    notifyListeners();
    return clear;
  }

  // Restored/externally assigned drafts have no disclosure provenance.
  set converseDraft(String value) {
    _converseDraft = value;
    _converseDraftScope = ContentScope.localOnly;
  }

  set agentDraft(String value) {
    _agentDraftRevision++;
    _agentDraft = value;
    _agentDraftScope = ContentScope.localOnly;
  }

  int converseCursor = 0;
  String? converseHistorySeededFor;
  int agentCursor = 0;

  bool converseEnabled = true;
  bool? converseOwnerEnabled;
  int? _converseOwnerRevision, _healthOwnerRevision;
  bool? _lastHealthEnabled;
  bool converseOwnerStatusStale = true;
  bool converseControlPending = false;
  bool? converseControlTarget;
  bool converseControlUncertain = false;
  int _converseControlRequest = 0;
  String? converseControlError;

  /// Intent is separate from resource availability. An outage is never sleep.
  bool get converseSleeping =>
      sessionAuthenticated &&
      client != null &&
      !converseOwnerStatusStale &&
      converseOwnerEnabled == false &&
      !converseControlPending &&
      !converseControlUncertain;

  bool get converseOwnerControlAvailable =>
      sessionAuthenticated &&
      client != null &&
      !converseOwnerStatusStale &&
      converseOwnerEnabled != null &&
      !converseControlPending &&
      !converseControlUncertain;
  bool busyConverse = false;
  bool busyAgent = false;

  /// Local turn nonce; audio from older nonces is dropped on arrival.
  int turnNonce = 0;
  int speechEpoch = 0;

  /// Separate voice-session generation for user-armed listening clips.
  /// Voice turns never reuse or clobber text-turn nonces.
  int voiceNonce = 0;
  int voiceEpoch = 0;

  List<AgentTask> tasks = [];

  /// Kept task rows remain inspectable after an outage; they are not fresh
  /// evidence for current character activity until the next successful read.
  bool tasksStatusStale = true;
  List<ApprovalRequest> approvals = [];

  /// Agent+Session backend/owner RAM only. Converse URL changes do not retire
  /// unknown exact approval-renewal outcomes.
  final Map<String, ApprovalReissueAttempt> approvalReissues = {};
  List<CommandDef>? commands; // null: registry unavailable (honest).
  bool commandsAvailable = false;

  String agentNotice = '';
  String? requestedAgentTaskId;
  bool openedFromConverseHandoff = false;

  /// External refresh trigger (views must not call notifyListeners directly).
  void touch() => notifyListeners();

  void setView(AppView next) {
    if (next != AppView.agent) {
      openedFromConverseHandoff = false;
    }
    view = next;
    notifyListeners();
  }

  void returnFromHandoffTask() {
    openedFromConverseHandoff = false;
    view = AppView.character;
    notifyListeners();
  }

  void setDraft(AppView which, String value) {
    if (which == AppView.character) {
      _converseDraftScope = value.trim().isEmpty
          ? ContentScope.localOnly
          : _converseDraft.trim().isEmpty
          ? selectedContentScope
          : _converseDraftScope.combine(selectedContentScope);
      _converseDraft = value;
    } else {
      _agentDraftRevision++;
      _agentDraftScope = value.trim().isEmpty
          ? ContentScope.localOnly
          : _agentDraft.trim().isEmpty
          ? selectedContentScope
          : _agentDraftScope.combine(selectedContentScope);
      _agentDraft = value;
    }
    notifyListeners();
  }

  ContentScope get selectedContentScope =>
      connection?.backendProfile.contentScope ?? ContentScope.localOnly;

  ContentScope draftScope(AppView which) =>
      which == AppView.character ? _converseDraftScope : _agentDraftScope;

  static bool providerAllowsScope(Object? info, ContentScope scope) {
    if (info is! Map || info['local'] is! bool) return false;
    final provider = info['provider'];
    final model = info['model'];
    if (provider is! String ||
        provider.trim().isEmpty ||
        model is! String ||
        model.trim().isEmpty) {
      return false;
    }
    if (info['local'] == true) return true;
    if (provider == 'meta' || model.toLowerCase().contains('contributor')) {
      return scope == ContentScope.publicSynthetic;
    }
    return scope != ContentScope.localOnly;
  }

  bool agentCanDisclose(ContentScope scope) =>
      agentCanInfer &&
      ((_trustedInjection && agentProvider == null) ||
          providerAllowsScope(agentProvider, scope));
  bool converseCanDisclose(ContentScope scope) =>
      converseCanInfer &&
      ((_trustedInjection && converseProvider == null) ||
          providerAllowsScope(converseProvider, scope));

  /// Compares service endpoints and the owner credential in memory only.
  /// Never logs, serializes or exposes the token; equality only.
  bool _sameBackend(ConnectionProfile a, ConnectionProfile b) =>
      _sameAgentBackend(a, b) && a.converseUrl == b.converseUrl;

  bool _sameAgentBackend(ConnectionProfile a, ConnectionProfile b) =>
      a.sessionUrl == b.sessionUrl &&
      a.agentUrl == b.agentUrl &&
      a.ownerIdentity == b.ownerIdentity;

  /// Positive per-role provider verification plus disclosure consent.
  /// Local metadata (local == true with nonempty provider/model) allows
  /// local inference under any profile. Cloud metadata (local == false)
  /// requires a matching disclosure profile, or metaContributor with exactly
  /// provider `meta` and model `muse-spark-1.3-contributor` (never
  /// substring matches). Private-cloud consent excludes Contributor targets;
  /// the pinned input scope is checked separately. Clean permits only local. Missing, malformed,
  /// or unconsented metadata fails closed.
  static bool providerAllows(Object? info, BackendProfile consent) {
    if (info is! Map) return false;
    final local = info['local'];
    final provider = info['provider'];
    final model = info['model'];
    if (local is! bool) return false;
    if (provider is! String || provider.trim().isEmpty) return false;
    if (model is! String || model.trim().isEmpty) return false;
    if (local) return true;
    switch (consent) {
      case BackendProfile.clean:
        return false;
      case BackendProfile.cloudDevelopment:
        return true;
      case BackendProfile.metaContributor:
        return provider == 'meta' && model == 'muse-spark-1.3-contributor';
      case BackendProfile.privateCloudAuthorized:
        return provider != 'meta' &&
            !model.toLowerCase().contains('contributor');
    }
  }

  /// Authenticated inference gates. Deterministic owner controls use
  /// [sessionAuthenticated] alone; inference submissions require the
  /// per-role flag as well.
  bool get agentCanInfer => sessionAuthenticated && agentInferenceAllowed;
  bool get converseCanInfer =>
      sessionAuthenticated &&
      converseInferenceAllowed &&
      client?.converseModels.hasUnconfirmedChange != true;

  Future<void> connect(
    ConnectionProfile profile, {
    KinaiyaClient? injected,
  }) async {
    _setNativeAudioSupport(
      const NativeAudioSupport.unknown(),
      stopCurrent: false,
    );
    _resetArtifacts();
    _saveAgentWorkspace();
    final previous = connection;
    final backendChanged = previous != null && !_sameBackend(previous, profile);
    final agentBackendChanged =
        previous != null && !_sameAgentBackend(previous, profile);
    _invalidateAgentWorkspace(clear: backendChanged);
    if (agentBackendChanged) approvalReissues.clear();
    tasksStatusStale = true;
    client?.close();
    _noticesPoll?.cancel();
    _resourcesPoll?.cancel();
    resourcesConfigured = null;
    resourceConverseDesired = null;
    resourceStatusStale = false;
    resourcePhase = '';
    _resourceController = null;
    _resourceRevision = -1;
    _resourceOwnerRevision = null;
    _resetConverseOwner();
    // The registry is honest only for its own connection: invalidate on
    // every (re)connect until the new registry loads.
    commands = null;
    commandsAvailable = false;
    // A new connection starts idle: already-sent Agent/Converse requests
    // cannot be recalled, but their late completions stay attributable to
    // the old generation (see ownsConnection) and must not own this one.
    // Task polling re-discovers backend work; the busy flags do not travel.
    busyAgent = false;
    busyConverse = false;
    turnNonce++;
    voiceNonce++;
    speechEpoch = 0;
    voiceEpoch = 0;
    if (backendChanged) {
      // A different backend must not reuse another backend's sessions,
      // tasks, approvals, drafts or history. Same-backend reconnect keeps
      // drafts/history by design (see disconnect).
      converseSession = null;
      agentSession = null;
      tasks = [];
      approvals = [];
      converseHistory.clear();
      agentHistory.clear();
      converseDraft = '';
      agentDraft = '';
      converseCursor = 0;
      agentCursor = 0;
      converseHistorySeededFor = null;
      _noticeSession = null;
      _noticeCursor = 0;
      _seenNotices.clear();
      _handoffs.clear();
      _handoffDecisionCursors.clear();
      _handoffRecoveryOffset = 0;
      agentNotice = '';
      requestedAgentTaskId = null;
      openedFromConverseHandoff = false;
    }
    final generation = ++_connectionGeneration;
    _sessionRenewal?.cancel();
    deviceNotice = null;
    connection = profile;
    _preferredBackendProfile = profile.backendProfile;
    _decisionsModelOptionsRead++;
    decisionsModelOptions = null;
    decisionsModelOptionsLoading = false;
    decisionsModelOptionsStatus = profile.decisionsUrl == null
        ? 'Decisions URL is not configured.'
        : 'Decisions model metadata has not been inspected.';
    _trustedInjection = injected != null;
    client = injected ?? clientFactory?.call(profile);
    // Per-role consent resets on every (re)connect until verified.
    sessionAuthenticated = false;
    agentInferenceAllowed = false;
    converseInferenceAllowed = false;
    agentProvider = null;
    converseProvider = null;
    streamingWindows = false;
    agentOnline = false;
    converseOnline = false;
    connected = false;
    if (injected != null) {
      // Explicitly trusted test seam (see existing tests): injected
      // transports bypass live health verification.
      _setNativeAudioSupport(
        NativeAudioSupport.fromHealth(const {}),
        stopCurrent: false,
      );
      sessionAuthenticated = true;
      agentInferenceAllowed = true;
      converseInferenceAllowed = true;
      agentOnline = true;
      converseOnline = true;
      connected = true;
      if (localSignInExchange != null ||
          localSignInState == LocalHostSignInState.connecting) {
        localSignInState = LocalHostSignInState.connected;
        localSignInError = null;
      }
    }
    connectionError = client == null
        ? 'Connection is not configured yet.'
        : injected != null
        ? null
        : 'Checking services…';
    notifyListeners();
    if (client != null && injected == null) {
      final verification = _verifyConnection(generation);
      // Independent Decisions owner metadata never depends on other role health.
      unawaited(refreshDecisionsModelOptions());
      await verification;
    }
  }

  Future<bool> _applyLocalSession(
    LocalSignInResult result,
    BackendProfile disclosure,
    KinaiyaClient? injected,
  ) async {
    final profile = result.toConnectionProfile(backendProfile: disclosure);
    await connect(profile, injected: injected);
    if (!identical(connection, profile)) return false;
    if (injected != null && !result.converseEnabled) {
      converseOnline = false;
      converseInferenceAllowed = false;
    }
    final verified = connected && sessionAuthenticated;
    localSignInState = verified
        ? LocalHostSignInState.connected
        : LocalHostSignInState.unavailable;
    localSignInError = verified ? null : connectionError;
    if (sessionAuthenticated && result.deviceId != null) {
      _scheduleSessionRenewal();
    }
    notifyListeners();
    return verified;
  }

  /// Host sessions last 8 hours. Elapsed time on this device's own clock avoids
  /// trusting the host's, and checking each minute covers a phone that slept.
  static const _renewAfter = Duration(hours: 7);

  void _scheduleSessionRenewal() {
    final startedAt = _artifactNow();
    final generation = _connectionGeneration;
    var renewing = false;
    _sessionRenewal?.cancel();
    _sessionRenewal = Timer.periodic(const Duration(minutes: 1), (timer) async {
      final age = _artifactNow().difference(startedAt);
      if (renewing || age < _renewAfter) return;
      // Reconnecting drops in-flight replies, so wait while the session lasts.
      if ((busyAgent || busyConverse) &&
          age < _renewAfter + const Duration(minutes: 50)) {
        return;
      }
      renewing = true;
      try {
        final result = await localSignInExchange!();
        if (generation != _connectionGeneration) return;
        await _applyLocalSession(result, connection!.backendProfile, null);
      } on LocalSignInException catch (error) {
        if (generation != _connectionGeneration || !error.proofRejected) return;
        timer.cancel();
        disconnect();
        localSignInState = LocalHostSignInState.unavailable;
        localRecoveryNeedsProof = true;
        localSignInError = error.message;
        notifyListeners();
      } catch (_) {
        // Unreachable host: keep the current session and try again.
      } finally {
        renewing = false;
      }
    });
  }

  /// Connects with a manually entered owner token, then pairs this device so
  /// the token is not needed again. The token itself is never stored.
  Future<void> connectAndRemember(ConnectionProfile profile) async {
    await connect(profile);
    final pairing = devicePairing;
    if (pairing == null ||
        profile.deviceId != null ||
        profile.ownerToken.startsWith('kny_sess_') ||
        !identical(connection, profile) ||
        !sessionAuthenticated) {
      return;
    }
    String? notice;
    try {
      await pairing.remember(profile);
    } on LocalSignInException catch (error) {
      notice = 'Connected, but not remembered: ${error.message}';
    } catch (_) {
      notice = 'Connected, but this device could not be remembered.';
    }
    if (!identical(connection, profile)) return;
    deviceNotice = notice;
    notifyListeners();
  }

  /// Signs in at [target] with a one-time code and stays signed in.
  Future<bool> pairDevice(String code, ConnectionProfile target) {
    deviceNotice = null;
    return recoverAccess(
      authorizationProof: code,
      backendProfile: target.backendProfile,
      customRecovery: (code) => devicePairing!.pair(code, target),
    );
  }

  /// Deletes this device's credential and revokes it on the host if reachable.
  Future<void> forgetDevice() async {
    final pairing = devicePairing;
    final owner = connection;
    if (pairing == null) return;
    var revoked = false;
    try {
      // Identify this device by its own credential, however it connected.
      final session = await pairing.signIn();
      await pairing.revoke(
        session.toConnectionProfile(
          backendProfile: owner?.backendProfile ?? _preferredBackendProfile,
        ),
        session.deviceId!,
      );
      revoked = true;
    } on LocalSignInException catch (error) {
      revoked = error.proofRejected; // The host already dropped it.
    } catch (_) {
      // Unreachable host: still remove the local credential.
    }
    String? notice;
    try {
      await pairing.forget();
      if (!revoked) {
        notice =
            'Signed out here, but the host could not be reached. Revoke this device from another signed-in device.';
      }
    } catch (_) {
      notice = 'The saved credential could not be deleted. Try again.';
    }
    disconnect();
    // Forget in-memory authority too, so Connect cannot silently reuse it.
    connection = null;
    connectionError = null;
    localSignInState = LocalHostSignInState.unavailable;
    localRecoveryNeedsProof = true;
    localSignInError = null;
    deviceNotice = notice;
    notifyListeners();
  }

  /// Exchanges a trusted local handoff for an in-memory owner session without
  /// requiring the user to type service URLs or an owner token. Preserves the
  /// current inference disclosure selection (`BackendProfile.clean` by default).
  Future<bool> attemptLocalSignIn({
    LocalSignInExchange? exchange,
    BackendProfile? backendProfile,
    KinaiyaClient? injected,
  }) async {
    final runner = exchange ?? localSignInExchange;
    final preservedDisclosure =
        backendProfile ??
        connection?.backendProfile ??
        _preferredBackendProfile;
    _preferredBackendProfile = preservedDisclosure;
    final request = ++_localSignInRequest;
    final generation = _connectionGeneration;
    localRecoveryNeedsProof = false;
    localSignInState = LocalHostSignInState.connecting;
    localSignInError = null;
    notifyListeners();
    if (runner == null) {
      localRecoveryNeedsProof = true;
      localSignInState = LocalHostSignInState.unavailable;
      localSignInError =
          'Local automatic sign-in unavailable. Retry local sign-in or use Advanced connection.';
      notifyListeners();
      return false;
    }
    try {
      final result = await runner();
      if (request != _localSignInRequest ||
          generation != _connectionGeneration) {
        return false;
      }
      return await _applyLocalSession(result, preservedDisclosure, injected);
    } catch (error) {
      if (request != _localSignInRequest ||
          generation != _connectionGeneration) {
        return false;
      }
      localSignInState = LocalHostSignInState.unavailable;
      if (error is LocalSignInException) {
        localRecoveryNeedsProof = error.proofRejected;
        if (error.code == 'LocalSignInExpired') {
          localSignInError =
              'Local sign-in handoff has expired. Click Recover access to restore your session.';
        } else if (error.code == 'LocalSignInDenied' &&
            error.message.contains('already been consumed')) {
          localSignInError =
              'Local sign-in handoff was already used. Click Recover access to restore your session.';
        } else if (error.code == 'LocalSignInDenied' &&
            error.message.contains(
              'Missing single-use local sign-in handoff cookie',
            )) {
          localSignInError =
              'This browser needs to be paired. Choose Recover access to connect.';
        } else if (error.code == 'LocalSignInStale') {
          localSignInError =
              'Host was restarted or owner credential rotated. Click Recover access or enter updated credentials.';
        } else if (error.code == 'StorageUnavailable') {
          localSignInError =
              'Private credential storage is missing or inaccessible. Check host permissions or run kinaiya init.';
        } else {
          localSignInError = error.message;
        }
      } else {
        final errStr = error.toString().replaceFirst(
          RegExp(r'^Exception:\s*'),
          '',
        );
        if (errStr.contains('Connection refused') ||
            errStr.contains('SocketException') ||
            errStr.contains('Failed to fetch') ||
            errStr.contains('ClientException')) {
          localSignInError =
              'Local host service is unreachable at 127.0.0.1. Ensure kinaiya start or kinaiya serve host is running.';
        } else {
          localSignInError = errStr;
        }
      }
      notifyListeners();
      return false;
    }
  }

  /// Recovers local owner access using a verified local authorization proof
  /// (e.g. from local credential file or challenge) without rotating credentials.
  Future<bool> recoverAccess({
    required String authorizationProof,
    BackendProfile? backendProfile,
    KinaiyaClient? injected,
    Future<LocalSignInResult> Function(String)? customRecovery,
  }) async {
    final preservedDisclosure =
        backendProfile ??
        connection?.backendProfile ??
        _preferredBackendProfile;
    _preferredBackendProfile = preservedDisclosure;
    final request = ++_localSignInRequest;
    final generation = _connectionGeneration;
    localRecoveryNeedsProof = false;
    localSignInState = LocalHostSignInState.connecting;
    localSignInError = null;
    notifyListeners();

    try {
      final result = customRecovery != null
          ? await customRecovery(authorizationProof)
          : await recoverLocalAccess(authorizationProof: authorizationProof);
      if (request != _localSignInRequest ||
          generation != _connectionGeneration) {
        return false;
      }
      return await _applyLocalSession(result, preservedDisclosure, injected);
    } catch (error) {
      if (request != _localSignInRequest ||
          generation != _connectionGeneration) {
        return false;
      }
      localSignInState = LocalHostSignInState.unavailable;
      if (error is LocalSignInException) {
        localSignInError = error.message;
      } else {
        localSignInError = error.toString().replaceFirst(
          RegExp(r'^Exception:\s*'),
          '',
        );
      }
      notifyListeners();
      return false;
    }
  }

  /// Atomically rotates the owner credential with explicit local authorization,
  /// invalidating previous sessions, and reconnects with the new authority.
  Future<LocalSignInResult?> rotateCredential({
    required String authorizationProof,
    BackendProfile? backendProfile,
    KinaiyaClient? injected,
    Future<LocalSignInResult> Function(String)? customRotation,
  }) async {
    final preservedDisclosure =
        backendProfile ??
        connection?.backendProfile ??
        _preferredBackendProfile;
    _preferredBackendProfile = preservedDisclosure;
    final request = ++_localSignInRequest;
    final generation = _connectionGeneration;
    localRecoveryNeedsProof = false;
    localSignInState = LocalHostSignInState.connecting;
    localSignInError = null;
    notifyListeners();

    try {
      final result = customRotation != null
          ? await customRotation(authorizationProof)
          : await rotateOwnerCredential(authorizationProof: authorizationProof);
      if (request == _localSignInRequest &&
          generation == _connectionGeneration) {
        await _applyLocalSession(result, preservedDisclosure, injected);
      }
      return result;
    } catch (error) {
      if (request != _localSignInRequest ||
          generation != _connectionGeneration) {
        return null;
      }
      localSignInState = LocalHostSignInState.unavailable;
      if (error is LocalSignInException) {
        localSignInError = error.message;
      } else {
        localSignInError = error.toString().replaceFirst(
          RegExp(r'^Exception:\s*'),
          '',
        );
      }
      notifyListeners();
      return null;
    }
  }

  /// Exports the owner token currently in memory to a browser file download.
  Future<bool> exportCurrentCredential({
    String filename = 'owner-login.txt',
  }) async {
    final token = connection?.ownerToken;
    if (token == null || token.isEmpty) return false;
    await exportCredential(filename, token);
    return true;
  }

  void invalidateDecisionsModelOptions() {
    _decisionsModelOptionsRead++;
    decisionsModelOptions = null;
    decisionsModelOptionsLoading = false;
    decisionsModelOptionsStatus =
        'Decisions selection save is unconfirmed. Check the original request in Models.';
    notifyListeners();
  }

  Future<void> refreshDecisionsModelOptions() async {
    final api = client, generation = _connectionGeneration;
    final classifier = api?.decisionsModels;
    final read = ++_decisionsModelOptionsRead;
    if (api == null || classifier == null) {
      decisionsModelOptions = null;
      decisionsModelOptionsLoading = false;
      decisionsModelOptionsStatus = 'Decisions URL is not configured.';
      notifyListeners();
      return;
    }
    bool current() =>
        ownsConnection(generation, api) &&
        identical(client?.decisionsModels, classifier) &&
        read == _decisionsModelOptionsRead;
    decisionsModelOptionsLoading = true;
    decisionsModelOptions = null;
    decisionsModelOptionsStatus = 'Reading Decisions model declarations…';
    notifyListeners();
    try {
      final snapshot = await classifier.inspect();
      if (!current()) return;
      decisionsModelOptions = snapshot;
      decisionsModelOptionsStatus = classifier.hasUnconfirmedChange
          ? 'A Decisions selection save is unresolved. Check the exact original request in Models.'
          : snapshot.selectedInfo == null
          ? 'Decisions classifier selection is unavailable.'
          : 'Decisions declarations inspected. Readiness has not been checked.';
    } catch (_) {
      if (!current()) return;
      decisionsModelOptions = null;
      decisionsModelOptionsStatus =
          'Decisions model options are unavailable. Other roles remain independent.';
    } finally {
      if (current()) {
        decisionsModelOptionsLoading = false;
        notifyListeners();
      }
    }
  }

  /// Reloads the Agent command registry for the current connection.
  /// Bounded read-only retries (no side effects, never executes).
  /// Stale completions from an old generation/client are dropped.
  Future<void> refreshCommands({int maxAttempts = 3}) async {
    final api = client;
    final generation = _connectionGeneration;
    if (api == null) return;
    final attempts = maxAttempts.clamp(1, 5);
    for (var attempt = 0; attempt < attempts; attempt++) {
      if (!ownsConnection(generation, api)) return;
      try {
        final next = await api.fetchCommands().timeout(
          const Duration(seconds: 3),
        );
        if (!ownsConnection(generation, api)) return;
        commands = next;
        commandsAvailable = next != null;
        notifyListeners();
        return;
      } catch (_) {
        if (!ownsConnection(generation, api)) return;
        if (attempt + 1 >= attempts) {
          commands = null;
          commandsAvailable = false;
          notifyListeners();
          return;
        }
        await Future<void>.delayed(Duration(milliseconds: 50 * (attempt + 1)));
      }
    }
  }

  Future<void> _verifyConnection(int generation) async {
    final api = client;
    if (api == null) return;
    final inferenceRead = _agentInferenceRead;
    final converseRead = _converseInferenceRead;
    try {
      await api.listSessions().timeout(const Duration(seconds: 10));
      if (generation != _connectionGeneration || !identical(api, client)) {
        return;
      }
      sessionAuthenticated = true;
      // Per-role health plus provider metadata, still generation-bound.
      // Each role fails closed independently; a healthy consented role
      // stays useful when the other role is missing, malformed,
      // unavailable or unconsented.
      Object? agentInfo;
      Object? converseInfo;
      final states = await Future.wait([
        api
            .agentCapabilities()
            .then((_) async {
              final harness = selectedAgentHarness;
              final health = await api.agentTargetHealth(
                harness == 'unassociated' ? null : harness,
              );
              agentInfo = health['provider'];
              return true;
            })
            .timeout(const Duration(seconds: 5))
            .catchError((Object _) => false),
        api
            .converseHealth()
            .then((v) {
              if (generation == _connectionGeneration &&
                  identical(api, client)) {
                applyConverseHealth(v);
                streamingWindows = v['streaming_windows'] == true;
              }
              converseInfo = v['provider'];
              return true;
            })
            .timeout(const Duration(seconds: 5))
            .catchError((Object _) => false),
      ]);
      if (generation != _connectionGeneration || !identical(api, client)) {
        return;
      }
      if (inferenceRead == _agentInferenceRead) {
        agentOnline = states[0];
        agentProvider = agentInfo is Map<String, Object?>
            ? agentInfo as Map<String, Object?>
            : agentInfo is Map
            ? (agentInfo as Map).cast<String, Object?>()
            : null;
        agentInferenceAllowed =
            agentOnline &&
            providerAllows(agentInfo, connection!.backendProfile);
      }
      if (converseRead == _converseInferenceRead) {
        converseOnline = states[1];
        converseProvider = converseInfo is Map<String, Object?>
            ? converseInfo as Map<String, Object?>
            : converseInfo is Map
            ? (converseInfo as Map).cast<String, Object?>()
            : null;
        converseInferenceAllowed =
            converseOnline &&
            !api.converseModels.hasUnconfirmedChange &&
            providerAllows(converseInfo, connection!.backendProfile);
      }
      connected =
          sessionAuthenticated &&
          (agentInferenceAllowed || converseInferenceAllowed);
      if (!connected) {
        if (localSignInState == LocalHostSignInState.connecting) {
          localSignInState = LocalHostSignInState.unavailable;
        }
        if (agentOnline || converseOnline) {
          // At least one service answered but no role earned consent:
          // disclosure, malformed, or missing provider metadata.
          connectionError =
              'Cloud inference is configured. Choose matching disclosure consent in Connection setup before sending text or audio.';
        } else {
          connectionError =
              'Agent host unreachable — Last check (${DateTime.now().toUtc().toIso8601String()}): session authenticated. Agent unavailable; Converse optional / not enabled.';
        }
      } else {
        if (localSignInExchange != null ||
            localSignInState == LocalHostSignInState.connecting) {
          localSignInState = LocalHostSignInState.connected;
          localSignInError = null;
        }
        final agentLabel = !agentOnline
            ? 'unavailable (Agent host unreachable)'
            : agentInferenceAllowed
            ? 'ready'
            : 'blocked (check disclosure consent)';
        final converseLabel = !converseOnline
            ? 'optional / not enabled'
            : converseInferenceAllowed
            ? (converseEnabled ? 'ready' : 'off')
            : 'blocked (check disclosure consent)';
        final prefix = agentOnline && !converseOnline
            ? 'Connected (Agent-only) — '
            : '';
        connectionError =
            '${prefix}Last check (${DateTime.now().toUtc().toIso8601String()}): session authenticated. Agent $agentLabel; Converse $converseLabel.';
      }
      _noticesPoll?.cancel();
      _resourcesPoll?.cancel();
      _noticesPoll = Timer.periodic(
        const Duration(seconds: 1),
        (_) => refreshNotices(),
      );
      _resourcesPoll = Timer.periodic(
        const Duration(seconds: 2),
        (_) => refreshResources(),
      );
      unawaited(refreshResources());
    } catch (_) {
      if (generation != _connectionGeneration) return;
      _agentInferenceRead++;
      _converseInferenceRead++;
      sessionAuthenticated = false;
      agentInferenceAllowed = false;
      converseInferenceAllowed = false;
      agentOnline = false;
      converseOnline = false;
      agentProvider = null;
      converseProvider = null;
      streamingWindows = false;
      _setNativeAudioSupport(const NativeAudioSupport.unknown());
      connected = false;
      if (localSignInState == LocalHostSignInState.connecting) {
        localSignInState = LocalHostSignInState.unavailable;
      }
      connectionError =
          'Session authentication or connection failed. Check setup.';
    }
    notifyListeners();
  }

  /// Revalidates Agent inference after a deterministic `/model` profile
  /// switch. Clears the previous grant first so no further Agent input is
  /// accepted until the new provider metadata is positively verified.
  /// Generation-bound: a reconnect during the check drops the stale result.
  void invalidateAgentInference() {
    _agentInferenceRead++;
    agentInferenceAllowed = false;
    agentProvider = null;
    connected =
        sessionAuthenticated &&
        (agentInferenceAllowed || converseInferenceAllowed);
    notifyListeners();
  }

  /// A current health observation cannot settle a model POST that may still
  /// commit later. Exact retained model changes keep Converse inference gated
  /// across reconnections until receipt or explicit revision-fenced release.
  int invalidateConverseInference() {
    final request = ++_converseInferenceRead;
    converseInferenceAllowed = false;
    converseProvider = null;
    _setNativeAudioSupport(const NativeAudioSupport.unknown());
    connected = sessionAuthenticated && agentInferenceAllowed;
    notifyListeners();
    return request;
  }

  Future<void> revalidateConverseInference({bool invalidate = true}) async {
    final api = client, profile = connection;
    final generation = _connectionGeneration;
    if (api == null || profile == null) return;
    // A metadata-only editor read must not interrupt an unchanged live call.
    // Save dispatch uses the explicit invalidation path before any POST.
    final request = invalidate
        ? invalidateConverseInference()
        : ++_converseInferenceRead;
    bool current() =>
        ownsConnection(generation, api) && request == _converseInferenceRead;
    if (!current()) return;
    try {
      final provider = await api.converseModels.providerInfo();
      if (!current()) return;
      converseOnline = true;
      converseProvider = provider?.body;
      converseInferenceAllowed =
          !api.converseModels.hasUnconfirmedChange &&
          providerAllows(provider?.body, profile.backendProfile);
      connected =
          sessionAuthenticated &&
          (agentInferenceAllowed || converseInferenceAllowed);
    } catch (_) {
      if (!current()) return;
      converseOnline = false;
      converseProvider = null;
      converseInferenceAllowed = false;
      _setNativeAudioSupport(const NativeAudioSupport.unknown());
      connected = sessionAuthenticated && agentInferenceAllowed;
    }
    notifyListeners();
  }

  Future<void> revalidateAgentInference() async {
    final api = client;
    final profile = connection;
    final generation = _connectionGeneration;
    if (api == null || profile == null) return;
    final selection = agentSelectionGeneration;
    final harness = selectedAgentHarness;
    late final int request;
    bool current() =>
        request == _agentInferenceRead &&
        ownsConnection(generation, api) &&
        selection == agentSelectionGeneration &&
        harness == selectedAgentHarness;
    invalidateAgentInference();
    request = _agentInferenceRead;
    try {
      await api.agentCapabilities().timeout(const Duration(seconds: 5));
      final health = await api.agentTargetHealth(
        harness == 'unassociated' ? null : harness,
      );
      if (!current()) return;
      agentOnline = true;
      final info = health['provider'];
      agentProvider = info is Map<String, Object?>
          ? info
          : info is Map
          ? info.cast<String, Object?>()
          : null;
      agentInferenceAllowed = providerAllows(info, profile.backendProfile);
      connected =
          sessionAuthenticated &&
          (agentInferenceAllowed || converseInferenceAllowed);
      final agentLabel = agentInferenceAllowed
          ? 'ready'
          : 'blocked (check disclosure consent)';
      final converseLabel = !converseOnline
          ? 'unavailable'
          : converseInferenceAllowed
          ? (converseEnabled ? 'ready' : 'off')
          : 'blocked (check disclosure consent)';
      connectionError =
          'Last check (${DateTime.now().toUtc().toIso8601String()}): session authenticated. Agent $agentLabel; Converse $converseLabel.';
    } catch (_) {
      if (!current()) return;
      agentOnline = false;
      agentInferenceAllowed = false;
      agentProvider = null;
      connected =
          sessionAuthenticated &&
          (agentInferenceAllowed || converseInferenceAllowed);
    }
    notifyListeners();
  }

  Future<void> refreshNotices() async {
    final api = client, session = converseSession;
    if (api == null || session == null || _pollingNotices) return;
    unawaited(refreshArtifacts());
    _pollingNotices = true;
    final generation = _connectionGeneration;
    try {
      if (_noticeSession != session.sessionId) {
        _noticeSession = session.sessionId;
        _noticeCursor = 0;
      }
      final entries = await api
          .transcript(
            sessionId: session.sessionId,
            after: _noticeCursor,
            limit: 100,
          )
          .timeout(const Duration(seconds: 5));
      if (!ownsConnection(generation, api) ||
          converseSession?.sessionId != session.sessionId ||
          converseSession?.threadId != session.threadId ||
          converseSession?.epoch != session.epoch) {
        return;
      }
      for (final entry in entries) {
        if (entry.sessionId != session.sessionId ||
            entry.threadId != session.threadId ||
            entry.epoch != session.epoch) {
          continue;
        }
        _observeHandoff(entry, session);
        _observeArtifact(entry);
        if (entry.sequence > _noticeCursor) _noticeCursor = entry.sequence;
        if (entry.epoch == session.epoch &&
            (entry.kind == 'conversation.window' ||
                entry.kind == 'routing.window_decided' ||
                entry.kind == 'routing.speech_directed' ||
                entry.kind == 'routing.window_status' ||
                entry.kind == 'converse.window_state' ||
                entry.kind == 'delivery.updated' ||
                entry.payload['window_source_id'] != null)) {
          if (!_seenNotices.add(entry.eventId)) continue;
          if (_seenNotices.length > 512) {
            _seenNotices.remove(_seenNotices.first);
          }
          if (entry.kind == 'conversation.window') {
            final id = entry.payload['utterance_id'] as String?;
            final index = converseHistory.indexWhere(
              (m) => m.utteranceId == id,
            );
            final message = ChatMsg(
              role: 'user',
              text: entry.text,
              eventId: entry.eventId,
              utteranceId: id,
              windowIndex:
                  (entry.payload['window_index'] as num?)?.toInt() ?? 0,
              windowRevision: (entry.payload['revision'] as num?)?.toInt() ?? 1,
              note: 'Live transcript',
            );
            if (index < 0) {
              converseHistory.add(message);
            } else if (message.windowIndex >
                    converseHistory[index].windowIndex ||
                (message.windowIndex == converseHistory[index].windowIndex &&
                    message.windowRevision >
                        converseHistory[index].windowRevision)) {
              converseHistory[index] = message;
            }
          } else if (entry.kind == 'conversation.converse' &&
              !converseHistory.any((m) => m.eventId == entry.eventId)) {
            converseHistory.add(
              ChatMsg(
                role: 'kinaiya',
                text: entry.text,
                eventId: entry.eventId,
                grounded: false,
              ),
            );
          }
          _windowEvents.add(entry);
          continue;
        }
        if (entry.epoch != session.epoch ||
            entry.origin != 'converse' ||
            entry.kind != 'conversation.converse' ||
            entry.payload['outcome_event_id'] == null ||
            !_seenNotices.add(entry.eventId)) {
          continue;
        }
        if (_seenNotices.length > 512) _seenNotices.remove(_seenNotices.first);
        if (!converseHistory.any((m) => m.eventId == entry.eventId)) {
          converseHistory.add(
            ChatMsg(
              role: 'kinaiya',
              text: entry.text,
              eventId: entry.eventId,
              grounded: true,
              note: 'Verified Agent result',
            ),
          );
        }
        _noticeEvents.add(entry);
      }
      await _recoverHandoffs(api, session, generation);
      if (!ownsConnection(generation, api)) return;
      notifyListeners();
    } catch (_) {
      // Durable cursor stays put on transport errors; next poll retries.
    } finally {
      _pollingNotices = false;
    }
  }

  HandoffNotice? handoffForMessage(ChatMsg message) {
    final session = converseSession;
    if (session == null) return null;
    return _handoffs.noticeForTurn(
      current: session,
      role: message.role,
      eventId: message.eventId,
      utteranceId: message.utteranceId,
      windowIndex: message.windowIndex,
      windowRevision: message.windowRevision,
      text: message.text,
    );
  }

  HandoffNotice? handoffNotice(String sourceEventId) {
    final session = converseSession;
    return _handoffs.noticeForSource(sourceEventId, session);
  }

  HandoffTaskDestinationStatus handoffTaskDestinationStatus(
    HandoffNotice notice,
  ) {
    if (!notice.hasConfirmedTaskIdentifier) {
      return HandoffTaskDestinationStatus.none;
    }
    if (!connected || !sessionAuthenticated || client == null) {
      return HandoffTaskDestinationStatus.unauthorized;
    }
    if (converseSession != null && !notice.matchesSession(converseSession!)) {
      return HandoffTaskDestinationStatus.stale;
    }
    final task = tasks
        .where((t) => t.taskId == notice.nativeTaskId)
        .firstOrNull;
    if (task == null) {
      return HandoffTaskDestinationStatus.missing;
    }
    if (agentSession != null &&
        agentSession!.sessionId == task.sessionId &&
        (agentSession!.threadId != task.threadId ||
            agentSession!.epoch != task.epoch)) {
      return HandoffTaskDestinationStatus.stale;
    }
    for (final session in agentWorkspaceSessions) {
      if (session.sessionId == task.sessionId &&
          (session.threadId != task.threadId || session.epoch != task.epoch)) {
        return HandoffTaskDestinationStatus.stale;
      }
    }
    return HandoffTaskDestinationStatus.known;
  }

  /// Resolves verified post-handoff task progress and final outcome for an
  /// already authorized, known task identifier using current owner task and
  /// approval state. Never infers success from generated Converse text, route
  /// choice, or a published artifact alone.
  HandoffTaskProgressSummary? handoffTaskProgress(HandoffNotice notice) {
    if (!notice.hasConfirmedTaskIdentifier) return null;
    final taskId = notice.nativeTaskId!;
    final destination = handoffTaskDestinationStatus(notice);
    switch (destination) {
      case HandoffTaskDestinationStatus.none:
        return null;
      case HandoffTaskDestinationStatus.unauthorized:
        return HandoffTaskProgressSummary(
          kind: HandoffTaskLifecycleKind.unknown,
          stateLabel: 'Task status: Unknown',
          detailText: 'Reconnect to check task $taskId progress.',
        );
      case HandoffTaskDestinationStatus.stale:
        return HandoffTaskProgressSummary(
          kind: HandoffTaskLifecycleKind.unknown,
          stateLabel: 'Task status: Unknown',
          detailText: 'Task $taskId belongs to an earlier session or epoch.',
        );
      case HandoffTaskDestinationStatus.missing:
        return HandoffTaskProgressSummary(
          kind: HandoffTaskLifecycleKind.unknown,
          stateLabel: 'Task status: Unknown',
          detailText: 'Task $taskId is unavailable in current Agent tasks.',
        );
      case HandoffTaskDestinationStatus.known:
        if (tasksStatusStale) {
          return HandoffTaskProgressSummary(
            kind: HandoffTaskLifecycleKind.unknown,
            stateLabel: 'Task status: Unknown',
            detailText:
                'Agent task status is currently unavailable for $taskId.',
          );
        }
        final task = tasks.firstWhere((t) => t.taskId == taskId);
        final pendingApprovals = approvals
            .where(
              (a) =>
                  a.taskId == task.taskId &&
                  a.sessionId == task.sessionId &&
                  a.threadId == task.threadId &&
                  a.epoch == task.epoch &&
                  a.objectiveRevision == task.objectiveRevision &&
                  a.status == 'pending' &&
                  !a.isExpired,
            )
            .toList();
        final currentEvidence = task.evidence
            .where((e) => e.objectiveRevision == task.objectiveRevision)
            .toList();
        final nativeEvidence = currentEvidence
            .where(
              (e) => const {
                'file',
                'command',
                'read',
                'search',
                'test',
              }.contains(e.kind),
            )
            .toList();
        switch (task.state) {
          case 'accepted':
          case 'queued':
            return const HandoffTaskProgressSummary(
              kind: HandoffTaskLifecycleKind.queued,
              stateLabel: 'Task queued',
              detailText: 'Waiting to run in Agent.',
              actionLabel: 'Open task',
            );
          case 'running':
          case 'verifying':
            return HandoffTaskProgressSummary(
              kind: HandoffTaskLifecycleKind.running,
              stateLabel: task.state == 'verifying'
                  ? 'Task verifying'
                  : 'Task running',
              detailText: currentEvidence.isEmpty
                  ? 'Running in Agent.'
                  : 'Running in Agent · ${currentEvidence.length} receipt${currentEvidence.length == 1 ? '' : 's'} recorded.',
              actionLabel: currentEvidence.isNotEmpty
                  ? 'Inspect evidence'
                  : 'Open task',
              evidenceCount: currentEvidence.length,
            );
          case 'awaiting_approval':
            final toolLabel =
                pendingApprovals.isNotEmpty &&
                    pendingApprovals.first.tool.isNotEmpty
                ? ' for ${pendingApprovals.first.tool}'
                : '';
            return HandoffTaskProgressSummary(
              kind: HandoffTaskLifecycleKind.awaitingApproval,
              stateLabel: 'Approval needed',
              detailText: 'Awaiting owner approval$toolLabel in Agent.',
              actionLabel: 'Review approval',
              pendingApprovalsCount: pendingApprovals.length,
            );
          case 'blocked':
          case 'paused':
          case 'cancel_requested':
            final stateLabel = switch (task.state) {
              'paused' => 'Task paused',
              'cancel_requested' => 'Cancellation requested',
              _ => 'Task blocked',
            };
            final reason = (task.error != null && task.error!.trim().isNotEmpty)
                ? task.error!.trim()
                : (task.summary.trim().isNotEmpty
                      ? task.summary.trim()
                      : 'Action required or blocked in Agent.');
            return HandoffTaskProgressSummary(
              kind: HandoffTaskLifecycleKind.blocked,
              stateLabel: stateLabel,
              detailText: reason,
              actionLabel: pendingApprovals.isNotEmpty
                  ? 'Review approval'
                  : 'Open task',
              pendingApprovalsCount: pendingApprovals.length,
            );
          case 'failed':
          case 'cancelled':
            final stateLabel = task.state == 'cancelled'
                ? 'Task cancelled'
                : 'Task failed';
            final reason = (task.error != null && task.error!.trim().isNotEmpty)
                ? task.error!.trim()
                : (task.summary.trim().isNotEmpty
                      ? task.summary.trim()
                      : 'Task did not complete in Agent.');
            return HandoffTaskProgressSummary(
              kind: HandoffTaskLifecycleKind.failed,
              stateLabel: stateLabel,
              detailText: reason,
              actionLabel: currentEvidence.isNotEmpty
                  ? 'Inspect evidence'
                  : 'Open task',
              evidenceCount: currentEvidence.length,
            );
          case 'succeeded':
            final verified =
                task.isGroundedSuccess && nativeEvidence.isNotEmpty;
            if (verified) {
              final summaryText = task.summary.trim().isNotEmpty
                  ? '${task.summary.trim()} (${nativeEvidence.length} verified receipt${nativeEvidence.length == 1 ? '' : 's'})'
                  : 'Succeeded with ${nativeEvidence.length} verified receipt${nativeEvidence.length == 1 ? '' : 's'}.';
              return HandoffTaskProgressSummary(
                kind: HandoffTaskLifecycleKind.succeededWithEvidence,
                stateLabel: 'Task succeeded',
                detailText: summaryText,
                actionLabel: 'Inspect evidence',
                evidenceCount: nativeEvidence.length,
              );
            }
            final unverifiedDetail = task.hasUnverifiedExternalOnly
                ? 'Finished with a tool or computation receipt only; task effects need independent evidence.'
                : (currentEvidence.isNotEmpty && nativeEvidence.isEmpty
                      ? 'Finished with artifact publication only; no independent completion evidence.'
                      : 'Finished without independent completion evidence.');
            return HandoffTaskProgressSummary(
              kind: HandoffTaskLifecycleKind.succeededUnverified,
              stateLabel: 'Finished (unverified)',
              detailText: unverifiedDetail,
              actionLabel: 'Open task',
              evidenceCount: currentEvidence.length,
            );
          default:
            return HandoffTaskProgressSummary(
              kind: HandoffTaskLifecycleKind.unknown,
              stateLabel: 'Task status: Unknown',
              detailText: 'Task $taskId reported an unrecognized state.',
            );
        }
    }
  }

  void openHandoffTask(HandoffNotice notice) {
    if (!notice.hasConfirmedTaskIdentifier) return;
    final taskId = notice.nativeTaskId!;
    final destination = handoffTaskDestinationStatus(notice);
    switch (destination) {
      case HandoffTaskDestinationStatus.none:
        return;
      case HandoffTaskDestinationStatus.unauthorized:
        requestedAgentTaskId = taskId;
        agentNotice =
            'Cannot open task $taskId: connection is not authenticated.';
        notifyListeners();
        return;
      case HandoffTaskDestinationStatus.stale:
        requestedAgentTaskId = taskId;
        openedFromConverseHandoff = true;
        agentNotice =
            'Task $taskId belongs to an earlier session or reset epoch and cannot be opened in the active session.';
        view = AppView.agent;
        notifyListeners();
        return;
      case HandoffTaskDestinationStatus.missing:
        requestedAgentTaskId = taskId;
        openedFromConverseHandoff = true;
        agentNotice =
            'Task $taskId is missing or retired in the current Agent task list.';
        view = AppView.agent;
        notifyListeners();
        return;
      case HandoffTaskDestinationStatus.known:
        final task = tasks.firstWhere((t) => t.taskId == taskId);
        final matchesActiveSession =
            agentSession != null &&
            agentSession!.sessionId == task.sessionId &&
            agentSession!.threadId == task.threadId &&
            agentSession!.epoch == task.epoch;
        if (!matchesActiveSession) {
          if (agentSession != null) {
            _saveAgentWorkspace();
          }
          final workspaceMatch = agentWorkspaceSessions
              .where(
                (s) =>
                    s.sessionId == task.sessionId &&
                    s.threadId == task.threadId &&
                    s.epoch == task.epoch,
              )
              .firstOrNull;
          final targetSession =
              workspaceMatch ??
              SessionInfo(
                sessionId: task.sessionId,
                threadId: task.threadId,
                epoch: task.epoch,
                channel: 'agent',
                harnessVersion: task.harnessVersion,
              );
          agentSession = targetSession;
          _agentWorkspace.lastSession = targetSession;
          _agentWorkspace.harness =
              targetSession.harnessVersion ??
              _agentWorkspace.harness ??
              'unassociated';
          final saved = _agentWorkspace.snapshots[_agentScope(targetSession)];
          if (saved != null) {
            _agentDraft = saved.draft;
            _agentDraftScope = saved.scope;
            agentHistory
              ..clear()
              ..addAll(saved.history);
            agentCursor = saved.cursor;
          }
        }
        requestedAgentTaskId = task.taskId;
        openedFromConverseHandoff = true;
        agentNotice = '';
        view = AppView.agent;
        notifyListeners();
    }
  }

  void _applyHandoff(HandoffNotice notice) {
    final id = 'handoff:${notice.sourceEventId}';
    final index = converseHistory.indexWhere(
      (message) => message.eventId == id,
    );
    final message = ChatMsg(
      role: 'system',
      text: notice.text,
      note: 'Agent handoff',
      eventId: id,
    );
    if (index < 0) {
      converseHistory.add(message);
    } else {
      converseHistory[index] = message;
    }
  }

  void _pruneInvalidatedHandoffs(SessionInfo session) {
    converseHistory.removeWhere((message) {
      final id = message.eventId;
      if (message.role != 'system' ||
          message.note != 'Agent handoff' ||
          id == null ||
          !id.startsWith('handoff:')) {
        return false;
      }
      final sourceId = id.substring('handoff:'.length);
      return _handoffs.noticeForSource(sourceId, session) == null;
    });
  }

  void _observeHandoff(JournalEntry entry, SessionInfo session) {
    final notice = _handoffs.observe(entry, session);
    if (entry.kind == 'conversation.user' &&
        entry.origin == 'authenticated-user') {
      final rev = (entry.payload['revision'] as num?)?.toInt() ?? 1;
      final index = converseHistory.indexWhere(
        (m) => m.role == 'user' && m.eventId == entry.eventId,
      );
      if (index >= 0 && rev > converseHistory[index].windowRevision) {
        final old = converseHistory[index];
        converseHistory[index] = ChatMsg(
          role: old.role,
          text: entry.text.isNotEmpty ? entry.text : old.text,
          eventId: old.eventId,
          note: old.note,
          grounded: old.grounded,
          utteranceId: old.utteranceId,
          windowIndex: old.windowIndex,
          windowRevision: rev,
        );
      }
      _pruneInvalidatedHandoffs(session);
    } else if (entry.kind == 'conversation.revision' &&
        const {'authenticated-user', 'converse'}.contains(entry.origin)) {
      final targetId = entry.payload['target_event_id'];
      final rev = entry.payload['revision'];
      if (targetId is String && rev is int) {
        final index = converseHistory.indexWhere(
          (m) => m.role == 'user' && m.eventId == targetId,
        );
        if (index >= 0 && rev >= converseHistory[index].windowRevision) {
          final old = converseHistory[index];
          final updatedText = entry.payload['text'];
          converseHistory[index] = ChatMsg(
            role: old.role,
            text: updatedText is String && updatedText.isNotEmpty
                ? updatedText
                : old.text,
            eventId: old.eventId,
            note: old.note,
            grounded: old.grounded,
            utteranceId: old.utteranceId,
            windowIndex: old.windowIndex,
            windowRevision: rev,
          );
        }
      }
      _pruneInvalidatedHandoffs(session);
    } else if (entry.kind == 'conversation.window') {
      _pruneInvalidatedHandoffs(session);
    }
    if (notice != null) _applyHandoff(notice);
    for (final recovered in _handoffs.drainPending(session)) {
      _applyHandoff(recovered);
    }
  }

  /// Resolve native causal dependencies only. Never replay historical audio,
  /// dialogue or Agent work. Each poll spends at most eight authenticated GETs;
  /// typed decision cursors survive short/byte-capped pages and transient failure.
  Future<void> _recoverHandoffs(
    KinaiyaClient api,
    SessionInfo session,
    int generation,
  ) async {
    bool current() =>
        ownsConnection(generation, api) &&
        converseSession?.sessionId == session.sessionId &&
        converseSession?.threadId == session.threadId &&
        converseSession?.epoch == session.epoch;
    final pending = _handoffs.pendingReceipts;
    final pendingIds = pending.map((entry) => entry.eventId).toSet();
    _handoffDecisionCursors.removeWhere((id, _) => !pendingIds.contains(id));
    if (pending.isEmpty) return;
    var budget = 8;
    final start = _handoffRecoveryOffset++ % pending.length;
    for (var n = 0; n < pending.length && budget >= 3; n++) {
      if (!current()) return;
      final receipt = pending[(start + n) % pending.length];
      if (receipt.causes.length != 1) {
        _handoffs.discardPending(receipt.eventId);
        continue;
      }
      final sourceId = receipt.payload['source_event_id'];
      if (sourceId is! String) continue;
      try {
        budget--;
        final fetched = await api
            .handoffEntry(sourceId, resolve: true)
            .timeout(const Duration(seconds: 3));
        if (!current()) return;
        var canonicalSourceId = sourceId;
        var source = fetched;
        if (receipt.kind == 'routing.classification_refused' &&
            fetched.kind == 'conversation.revision') {
          final targetId = fetched.payload['target_event_id'];
          if (fetched.eventId != sourceId ||
              receipt.causes.single != fetched.eventId ||
              fetched.sessionId != session.sessionId ||
              fetched.threadId != session.threadId ||
              fetched.epoch != session.epoch ||
              !const {
                'authenticated-user',
                'converse',
              }.contains(fetched.origin) ||
              targetId is! String ||
              fetched.payload['revision'] !=
                  receipt.payload['source_revision']) {
            _handoffs.discardPending(receipt.eventId);
            continue;
          }
          canonicalSourceId = targetId;
          budget--;
          source = await api
              .handoffEntry(canonicalSourceId, resolve: true)
              .timeout(const Duration(seconds: 3));
          if (!current()) return;
        }
        final validSourceSequence =
            receipt.kind == 'routing.classification_refused'
            ? source.kind == 'conversation.user' &&
                  source.sequence < receipt.sequence &&
                  (receipt.payload['source_sequence'] == null ||
                      source.sequence == receipt.payload['source_sequence'])
            : source.sequence == receipt.payload['source_sequence'];
        if (source.eventId != canonicalSourceId ||
            source.sessionId != session.sessionId ||
            source.threadId != session.threadId ||
            source.epoch != session.epoch ||
            source.origin != 'authenticated-user' ||
            !const {
              'conversation.user',
              'conversation.window',
            }.contains(source.kind) ||
            !validSourceSequence ||
            (source.payload['revision'] ?? 1) !=
                receipt.payload['source_revision']) {
          _handoffs.discardPending(receipt.eventId);
          continue;
        }
        final JournalEntry cause;
        if (fetched.kind == 'conversation.revision' &&
            receipt.causes.single == fetched.eventId) {
          cause = fetched;
        } else {
          budget--;
          cause = await api
              .handoffEntry(receipt.causes.single)
              .timeout(const Duration(seconds: 3));
          if (!current()) return;
        }
        if (cause.eventId != receipt.causes.single ||
            cause.sessionId != session.sessionId ||
            cause.threadId != session.threadId ||
            cause.epoch != session.epoch ||
            cause.sequence >= receipt.sequence) {
          _handoffs.discardPending(receipt.eventId);
          continue;
        }

        if (source.kind == 'conversation.window') {
          if (!((receipt.kind == 'routing.window_status' &&
                  cause.eventId == canonicalSourceId &&
                  cause.kind == 'conversation.window') ||
              (receipt.kind == 'routing.window_dispatch' &&
                  cause.kind == 'routing.window_decided' &&
                  cause.origin == 'decisions'))) {
            _handoffs.discardPending(receipt.eventId);
            continue;
          }
          final utterance = source.payload['utterance_id'];
          if (utterance is! String) continue;
          budget--;
          final latest = await api
              .handoffLatestWindow(
                sessionId: session.sessionId,
                epoch: session.epoch,
                utteranceId: utterance,
              )
              .timeout(const Duration(seconds: 3));
          if (!current()) return;
          if (latest == null ||
              latest.sessionId != session.sessionId ||
              latest.threadId != session.threadId ||
              latest.epoch != session.epoch ||
              latest.payload['utterance_id'] != utterance ||
              latest.kind != 'conversation.window' ||
              latest.origin != 'authenticated-user' ||
              latest.sequence < source.sequence ||
              latest.payload['window_index'] is! int ||
              (latest.payload['window_index'] as int) < 0 ||
              latest.payload['revision'] is! int ||
              (latest.payload['revision'] as int) < 1 ||
              latest.payload['text'] is! String) {
            continue;
          }
          _handoffs.observe(source, session);
          _handoffs.observe(cause, session);
          _handoffs.observe(latest, session);
          final notice = _handoffs.observe(receipt, session);
          if (notice != null) _applyHandoff(notice);
          continue;
        }
        if (source.kind != 'conversation.user' ||
            !((cause.kind == 'conversation.user' &&
                    cause.eventId == canonicalSourceId &&
                    cause.origin == 'authenticated-user' &&
                    receipt.payload['source_revision'] == 1) ||
                (cause.kind == 'conversation.revision' &&
                    const {
                      'authenticated-user',
                      'converse',
                    }.contains(cause.origin) &&
                    cause.payload['target_event_id'] == canonicalSourceId &&
                    cause.payload['revision'] == source.payload['revision'] &&
                    cause.sequence > source.sequence))) {
          _handoffs.discardPending(receipt.eventId);
          continue;
        }
        _handoffs.observe(source, session);
        _handoffs.observe(cause, session);
        if (receipt.kind == 'routing.classification_refused') {
          final notice = _handoffs.observe(receipt, session);
          if (notice != null) _applyHandoff(notice);
          continue;
        }
        var cursor = _handoffDecisionCursors[receipt.eventId] ?? cause.sequence;
        while (budget > 0 && current()) {
          budget--;
          final page = await api
              .handoffDecisions(
                sessionId: session.sessionId,
                threadId: session.threadId,
                after: cursor,
              )
              .timeout(const Duration(seconds: 3));
          if (!current()) return;
          if (page.isEmpty) {
            _handoffs.discardPending(receipt.eventId);
            break;
          }
          var sequence = cursor;
          for (final entry in page) {
            if (entry.sequence <= sequence ||
                entry.sessionId != session.sessionId ||
                entry.threadId != session.threadId ||
                entry.epoch != session.epoch ||
                entry.kind != 'routing.decided' ||
                entry.origin != 'decisions') {
              throw const FormatException('Invalid native decision page.');
            }
            sequence = entry.sequence;
          }
          for (final entry in page) {
            if (entry.sequence >= receipt.sequence) break;
            _handoffs.observe(entry, session);
          }
          cursor = sequence;
          _handoffDecisionCursors[receipt.eventId] = cursor;
          final notice = _handoffs.observe(receipt, session);
          if (notice != null) _applyHandoff(notice);
          if (!_handoffs.pendingReceipts.any(
            (entry) => entry.eventId == receipt.eventId,
          )) {
            break;
          }
          if (cursor >= receipt.sequence) {
            _handoffs.discardPending(receipt.eventId);
            break;
          }
        }
      } catch (_) {
        if (!current()) return;
        // Native lookup failure leaves the pending receipt and cursor for a
        // later bounded read. No acknowledgment or task is invented.
      }
    }
  }

  void _resetConverseOwner() {
    converseOwnerEnabled = null;
    _converseOwnerRevision = _healthOwnerRevision = null;
    _lastHealthEnabled = null;
    converseOwnerStatusStale = true;
    converseControlPending = converseControlUncertain = false;
    converseControlTarget = null;
    converseControlError = null;
  }

  bool _acceptConverseOwner(bool enabled, int revision) {
    final previous = _converseOwnerRevision;
    if (revision < 0 ||
        revision > 9007199254740991 ||
        (previous != null &&
            (revision < previous ||
                (revision == previous && converseOwnerEnabled != enabled)))) {
      return false;
    }
    _converseOwnerRevision = revision;
    converseOwnerEnabled = enabled;
    converseOwnerStatusStale = false;
    if (converseControlUncertain && enabled == converseControlTarget) {
      converseControlUncertain = false;
      converseControlError = null;
      if (!converseControlPending) converseControlTarget = null;
    }
    return true;
  }

  /// Validate the optional required-runtime part of health/control responses.
  static bool _requiredDecisionsReady(Map<String, Object?> availability) {
    // Older health/control responses retain their two-factor invariant.
    if (!availability.containsKey('decisions')) return true;
    final dependency = availability['decisions'];
    if (dependency is! Map ||
        dependency.length != 3 ||
        dependency['required'] != true) {
      throw const FormatException('Invalid required Decisions state');
    }
    final ready = dependency['ready'];
    final phase = dependency['state'];
    if (ready is! bool ||
        phase is! String ||
        !const {
          'starting',
          'ready',
          'unavailable',
          'stale',
          'stopped',
          'cleanup_unavailable',
        }.contains(phase) ||
        ready != (phase == 'ready')) {
      throw const FormatException('Invalid required Decisions state');
    }
    return ready;
  }

  /// Apply only a health read already bound to the live client/generation.
  /// Legacy effective-only health cannot establish intentional sleep.
  void applyConverseHealth(
    Map<String, Object?> health, {
    bool updateNativeAudio = true,
  }) {
    final observedRevision = health['owner_intent_revision'];
    if (observedRevision is int &&
        _converseOwnerRevision != null &&
        observedRevision < _converseOwnerRevision!) {
      return;
    }
    final wasEnabled = converseEnabled;
    converseOwnerStatusStale = true;
    Never invalid(String message) {
      _setNativeAudioSupport(const NativeAudioSupport.unknown());
      _lastHealthEnabled = null;
      if (wasEnabled) _stopUnavailableConverse();
      converseEnabled = false;
      throw FormatException(message);
    }

    if (health['enabled'] is! bool) {
      invalid('Invalid Converse availability');
    }
    late final bool decisionsReady;
    try {
      decisionsReady = _requiredDecisionsReady(health);
    } on FormatException {
      invalid('Invalid required Decisions state');
    }
    if (!decisionsReady && health['enabled'] == true) {
      invalid('Invalid Converse dependency availability');
    }
    if (health.containsKey('owner_enabled') ||
        health.containsKey('owner_intent_revision')) {
      final owner = health['owner_enabled'];
      final revision = health['owner_intent_revision'];
      if (owner is! bool ||
          revision is! int ||
          health['resource_enabled'] is! bool ||
          health['enabled'] !=
              (owner && health['resource_enabled'] == true && decisionsReady) ||
          !_acceptConverseOwner(owner, revision)) {
        invalid('Invalid Converse owner intent');
      }
      _healthOwnerRevision = revision;
    }
    _lastHealthEnabled = health['enabled'] == true;
    if (updateNativeAudio) {
      _setNativeAudioSupport(NativeAudioSupport.fromHealth(health));
    }
    _applyEffectiveConverseHealth();
    if (wasEnabled && !converseEnabled) {
      _stopUnavailableConverse();
    }
  }

  void _stopUnavailableConverse() {
    converseEnabled = false;
    turnNonce++;
    voiceNonce++;
    speechEpoch++;
    busyConverse = false;
    _resourceStops.add(_converseOwnerRevision ?? -1);
  }

  void _applyEffectiveConverseHealth() {
    converseEnabled =
        _lastHealthEnabled == true &&
        converseOwnerEnabled != false &&
        !converseControlPending &&
        !converseControlUncertain &&
        !resourceStatusStale &&
        (resourcesConfigured != true || resourcePhase == 'ready');
  }

  /// Read after an uncertain write; this never repeats the mutation.
  Future<bool> refreshConverseAvailability() async {
    final api = client;
    final generation = _connectionGeneration;
    if (api == null || !sessionAuthenticated) return false;
    try {
      final health = await api.converseHealth().timeout(
        const Duration(seconds: 5),
      );
      if (!ownsConnection(generation, api)) return false;
      applyConverseHealth(health);
      // An opposite snapshot cannot prove a timed-out request will not apply
      // later. Resolve only when its requested choice is actually observed.
      if (converseControlUncertain) {
        if (converseOwnerStatusStale ||
            converseOwnerEnabled != converseControlTarget) {
          notifyListeners();
          return false;
        }
        converseControlUncertain = false;
        applyConverseHealth(health);
        if (!converseControlPending) converseControlTarget = null;
      }
      converseControlError = null;
      notifyListeners();
      return !converseOwnerStatusStale;
    } catch (_) {
      if (!ownsConnection(generation, api)) return false;
      _setNativeAudioSupport(const NativeAudioSupport.unknown());
      converseOwnerStatusStale = true;
      _lastHealthEnabled = null;
      if (converseEnabled) _stopUnavailableConverse();
      notifyListeners();
      return false;
    }
  }

  void _completeConverseControl(Map<String, Object?> result, bool enabled) {
    final decisionsReady = _requiredDecisionsReady(result);
    final revision = result['owner_intent_revision'];
    if (result['owner_enabled'] != enabled ||
        revision is! int ||
        revision < 0 ||
        revision > 9007199254740991 ||
        result['resource_enabled'] is! bool ||
        result['enabled'] !=
            (enabled && result['resource_enabled'] == true && decisionsReady)) {
      throw const FormatException('Owner choice was not confirmed');
    }
    final uncertain = converseControlUncertain;
    converseControlUncertain = false;
    try {
      if (revision < (_converseOwnerRevision ?? -1)) {
        // A newer observed owner action wins. The original HTTP operation has
        // now completed, so a fresh read may reconcile effective availability.
        unawaited(refreshConverseAvailability());
      } else {
        applyConverseHealth(result, updateNativeAudio: false);
      }
    } catch (_) {
      converseControlUncertain = uncertain;
      rethrow;
    }
    converseControlError = null;
  }

  bool _converseControlRejected(Object error) =>
      error is ApiException &&
      const [400, 401, 403, 404, 405, 422].contains(error.status);

  /// Owner choice only: no Agent mutation, provider switch or microphone arm.
  /// beforeSleep invalidates the existing local audio owners synchronously.
  Future<void> setConverseEnabled(
    bool enabled, {
    VoidCallback? beforeSleep,
  }) async {
    final api = client;
    final generation = _connectionGeneration;
    if (api == null || !converseOwnerControlAvailable) return;
    converseControlPending = true;
    converseControlTarget = enabled;
    final request = ++_converseControlRequest;
    converseControlError = null;
    if (!enabled) {
      converseEnabled = false;
      turnNonce++;
      voiceNonce++;
      speechEpoch++;
      busyConverse = false;
      beforeSleep?.call();
    }
    notifyListeners();
    var timedOut = false;
    try {
      final response = api.setConverseEnabled(enabled);
      // Future.timeout does not recall an HTTP request. Keep its completion
      // attributable to this operation rather than allowing a blind retry.
      unawaited(
        response.then(
          (result) {
            if (!timedOut ||
                !ownsConnection(generation, api) ||
                request != _converseControlRequest) {
              return;
            }
            try {
              _completeConverseControl(result, enabled);
              converseControlTarget = null;
              notifyListeners();
            } catch (_) {
              /* The original outcome remains unconfirmed. */
            }
          },
          onError: (Object error) {
            if (!timedOut ||
                !ownsConnection(generation, api) ||
                request != _converseControlRequest ||
                !_converseControlRejected(error)) {
              return;
            }
            converseControlUncertain = false;
            converseControlTarget = null;
            unawaited(refreshConverseAvailability());
            notifyListeners();
          },
        ),
      );
      final result = await response.timeout(const Duration(seconds: 8));
      if (!ownsConnection(generation, api)) return;
      _completeConverseControl(result, enabled);
    } catch (error) {
      if (!ownsConnection(generation, api)) return;
      timedOut = error is TimeoutException;
      converseOwnerStatusStale = true;
      // These explicit rejections precede native owner mutation. Transport
      // failures and 503 may follow persistence and remain uncertain.
      final rejected = _converseControlRejected(error);
      converseControlUncertain = !rejected;
      converseControlError =
          '${enabled ? 'Wake' : 'Sleep'} is unconfirmed. Check host status before trying again.';
      final confirmed = await refreshConverseAvailability();
      if (!ownsConnection(generation, api)) return;
      if (!confirmed || converseOwnerEnabled != enabled) {
        converseControlError = rejected && confirmed
            ? '${enabled ? 'Wake' : 'Sleep'} was not applied. Host state was checked.'
            : '${enabled ? 'Wake' : 'Sleep'} is unconfirmed. Check host status before trying again.';
      }
    } finally {
      if (ownsConnection(generation, api)) {
        converseControlPending = false;
        if (!converseControlUncertain) converseControlTarget = null;
        _applyEffectiveConverseHealth();
        notifyListeners();
      }
    }
  }

  Future<void> refreshResources({bool force = false}) async {
    final api = client;
    if (api == null || _pollingResources) {
      return;
    }
    if (resourcesConfigured == false && !force) {
      await refreshConverseAvailability();
      return;
    }
    _pollingResources = true;
    final generation = _connectionGeneration;
    try {
      final status = await api.resourceStatus().timeout(
        const Duration(seconds: 4),
      );
      if (!ownsConnection(generation, api)) return;
      if (status['configured'] == false) {
        resourcesConfigured = false;
        resourceConverseDesired = null;
        resourceStatusStale = false;
        notifyListeners();
        return;
      }
      final policy = status['policy'];
      if (policy is! Map ||
          policy['revision'] is! int ||
          policy['desired_converse'] is! bool ||
          policy['phase'] is! String ||
          status['controller_id'] is! String) {
        throw const FormatException('Invalid resource status');
      }
      resourcesConfigured = true;
      final wasStale = resourceStatusStale;
      resourceStatusStale = false;
      final controller = status['controller_id'] as String;
      final revision = (policy['revision'] as num).toInt();
      final ownerRevision = policy['owner_intent_revision'];
      if (ownerRevision != null &&
          (ownerRevision is! int ||
              ownerRevision < 0 ||
              ownerRevision > 9007199254740991)) {
        throw const FormatException('Invalid Converse owner revision');
      }
      final controllerChanged = _resourceController != controller;
      if (controllerChanged) {
        _resourceController = controller;
        _resourceRevision = -1;
        _resourceOwnerRevision = null;
      }
      if (revision < _resourceRevision) {
        throw const FormatException('Obsolete resource status');
      }
      if (_resourceOwnerRevision != null &&
          (ownerRevision is! int || ownerRevision < _resourceOwnerRevision!)) {
        throw const FormatException('Obsolete Converse owner intent');
      }
      // Owner intent can change immediately while a restoration still holds
      // the controller lock. Its revision is independent of worker progress.
      if (revision == _resourceRevision &&
          ownerRevision == _resourceOwnerRevision &&
          !wasStale &&
          !converseOwnerStatusStale) {
        await _refreshRestoredConverse();
        return;
      }
      _resourceRevision = revision;
      _resourceOwnerRevision = ownerRevision is int ? ownerRevision : null;
      if (ownerRevision is int && sessionAuthenticated) {
        if (controllerChanged && _healthOwnerRevision == null) {
          _converseOwnerRevision = null;
        }
        if (!_acceptConverseOwner(
          policy['desired_converse'] as bool,
          ownerRevision,
        )) {
          throw const FormatException('Obsolete Converse owner intent');
        }
      }
      resourcePhase = policy['phase'] as String? ?? 'failed';
      resourceConverseDesired = policy['desired_converse'] as bool;
      converseEnabled =
          resourcePhase == 'ready' &&
          policy['desired_converse'] == true &&
          converseOwnerEnabled != false &&
          _lastHealthEnabled != false &&
          !converseControlPending &&
          !converseControlUncertain;
      if (!converseEnabled) {
        turnNonce++;
        voiceNonce++;
        speechEpoch++;
        busyConverse = false;
        _resourceStops.add(revision);
      }
      notifyListeners();
      await _refreshRestoredConverse();
    } catch (_) {
      if (!ownsConnection(generation, api)) return;
      if (!resourceStatusStale && resourcesConfigured == true) {
        turnNonce++;
        voiceNonce++;
        speechEpoch++;
        busyConverse = false;
        converseEnabled = false;
        _resourceStops.add(-1);
      }
      resourceStatusStale = true;
      if (resourcesConfigured == true) converseOwnerStatusStale = true;
      notifyListeners();
    } finally {
      _pollingResources = false;
    }
  }

  Future<void> _refreshRestoredConverse() async {
    if (resourcePhase == 'ready' &&
        resourceConverseDesired == true &&
        converseOwnerEnabled != false &&
        _lastHealthEnabled == false &&
        !converseControlPending &&
        !converseControlUncertain) {
      // Resource readiness is not a receipt that Converse reopened its gate.
      // Recheck actual availability, including on unchanged ready snapshots.
      await refreshConverseAvailability();
    }
  }

  void disconnect() {
    _setNativeAudioSupport(
      const NativeAudioSupport.unknown(),
      stopCurrent: false,
    );
    _resetArtifacts();
    _saveAgentWorkspace();
    _invalidateAgentWorkspace();
    _connectionGeneration++;
    _sessionRenewal?.cancel();
    _decisionsModelOptionsRead++;
    decisionsModelOptions = null;
    decisionsModelOptionsLoading = false;
    decisionsModelOptionsStatus = 'Decisions model options are disconnected.';
    _noticesPoll?.cancel();
    _resourcesPoll?.cancel();
    client?.close();
    client = null;
    connected = false;
    tasksStatusStale = true;
    resourceConverseDesired = null;
    _resetConverseOwner();
    sessionAuthenticated = false;
    agentInferenceAllowed = false;
    converseInferenceAllowed = false;
    agentOnline = false;
    converseOnline = false;
    agentProvider = null;
    converseProvider = null;
    streamingWindows = false;
    turnNonce++;
    voiceNonce++;
    speechEpoch = 0;
    voiceEpoch = 0;
    converseSession = null;
    agentSession = null;
    // Registry is connection-scoped: a disconnected view must report it
    // unavailable instead of showing the previous backend's commands.
    commands = null;
    commandsAvailable = false;
    // Drafts and history are preserved across same-backend reconnect by
    // design. Cross-backend isolation is applied in connect(), which can
    // compare endpoints and credentials; disconnect alone keeps them so a
    // same-backend reconnect restores them.
    notifyListeners();
  }

  @override
  void dispose() {
    _setNativeAudioSupport(
      const NativeAudioSupport.unknown(),
      stopCurrent: false,
    );
    _invalidateAgentWorkspace();
    _connectionGeneration++;
    _decisionsModelOptionsRead++;
    decisionsModelOptions = null;
    decisionsModelOptionsLoading = false;
    decisionsModelOptionsStatus = 'Decisions model options are disconnected.';
    _noticesPoll?.cancel();
    _resourcesPoll?.cancel();
    _sessionRenewal?.cancel();
    client?.close();
    _noticeEvents.close();
    _windowEvents.close();
    _resourceStops.close();
    super.dispose();
  }

  /// Explicit owner navigation creates a fresh identity; it never resets or
  /// deletes the previous native session, history, or Agent work.
  Future<SessionInfo> startNewConverseSession({required bool Function() idle}) {
    final pending = _newConverseSession;
    if (pending != null) return pending;
    final api = client, previous = converseSession;
    final generation = _connectionGeneration;
    if (api == null || !sessionAuthenticated || busyConverse || !idle()) {
      throw StateError('Conversation is not idle');
    }
    final selection = ++_converseSessionSelection;
    bool current() =>
        ownsConnection(generation, api) &&
        selection == _converseSessionSelection &&
        identical(converseSession, previous) &&
        !busyConverse &&
        idle();
    late final Future<SessionInfo> original;
    original = () async {
      // Publish pending ownership before the only side-effecting request.
      await Future<void>.value();
      try {
        if (!current()) throw StateError('Conversation changed');
        final created = await api.createSession('converse', name: 'Converse');
        if (!current() ||
            created.channel != 'converse' ||
            created.epoch < 1 ||
            created.sessionId == previous?.sessionId) {
          throw StateError('New conversation was not confirmed');
        }
        turnNonce++;
        voiceNonce++;
        speechEpoch = voiceEpoch = 0;
        nativeAudioSourceGeneration++;
        converseSession = created;
        converseHistory.clear();
        converseCursor = 0;
        converseHistorySeededFor = null;
        _noticeSession = created.sessionId;
        _noticeCursor = 0;
        _seenNotices.clear();
        _handoffs.clear();
        _resetArtifacts();
        notifyListeners();
        return created;
      } finally {
        if (identical(_newConverseSession, original)) {
          _newConverseSession = null;
          if (ownsConnection(generation, api)) notifyListeners();
        }
      }
    }();
    _newConverseSession = original;
    notifyListeners();
    return original;
  }

  /// Reuses an existing named session for [channel] when the backend lists
  /// one, otherwise creates it. Explicit IDs persist across same-backend
  /// reconnect. A stale acquisition (old generation/client) never mutates
  /// the new connection: it throws instead of installing a foreign session.
  /// Already-sent session requests cannot be recalled.
  Future<SessionInfo> ensureSession(String channel, {String name = ''}) async {
    final api = client;
    final generation = _connectionGeneration;
    if (api == null) throw StateError('Not connected');
    if (channel == 'converse' && converseSessionCreating) {
      throw StateError('New conversation is being created');
    }
    if (channel == 'converse' && converseSession != null) {
      return converseSession!;
    }
    if (channel == 'agent' && agentIdentitySelecting) {
      throw StateError('Agent session identity is being verified');
    }
    if (channel == 'agent' && selectedAgentHarness != null) {
      if (agentSession != null) return agentSession!;
      final created = await createSelectedAgentSession(name: name);
      if (!ownsConnection(generation, api) ||
          created == null ||
          agentSession == null ||
          _agentScope(created) != _agentScope(agentSession!)) {
        throw StateError('Agent session creation was not confirmed');
      }
      return created;
    }
    final selection = agentSelectionGeneration;
    final converseSelection = _converseSessionSelection;
    bool current() =>
        ownsConnection(generation, api) &&
        (channel != 'converse' ||
            converseSelection == _converseSessionSelection) &&
        (channel != 'agent' || selection == agentSelectionGeneration);
    final listed = await api.listSessions();
    if (!current()) {
      throw StateError('Connection changed during session acquisition');
    }
    SessionInfo? match;
    for (final s in listed) {
      if (s.channel == channel && (name.isEmpty || s.name == name)) {
        match = s;
        break;
      }
    }
    // Recheck before the side-effecting create: a stale list must not
    // create a session on the old client into the new connection.
    if (!current()) {
      throw StateError('Connection changed during session acquisition');
    }
    final session = match ?? await api.createSession(channel, name: name);
    if (!current()) {
      throw StateError('Connection changed during session acquisition');
    }
    if (channel == 'converse') {
      if (converseSession?.sessionId != session.sessionId) {
        try {
          final seed = await api.recent(sessionId: session.sessionId, limit: 1);
          if (!current()) {
            throw StateError('Connection changed during session acquisition');
          }
          _noticeSession = session.sessionId;
          _noticeCursor = seed.isEmpty ? 0 : seed.last.sequence;
        } catch (_) {
          if (!current()) rethrow;
          /* A later cursor poll can retry. */
        }
      }
      if (!current()) {
        throw StateError('Connection changed during session acquisition');
      }
      converseSession = session;
    } else {
      if (!current()) {
        throw StateError('Connection changed during session acquisition');
      }
      agentSession = session;
    }
    notifyListeners();
    return session;
  }

  /// Retain the source identity supplied by native typed-turn acceptance.
  /// Acceptance of conversation input itself is not Agent acceptance.
  void acceptedConverseSource(
    SessionInfo session,
    Object? eventId,
    int userIndex,
  ) {
    if (eventId is! String ||
        converseSession?.sessionId != session.sessionId ||
        converseSession?.threadId != session.threadId ||
        converseSession?.epoch != session.epoch) {
      return;
    }
    if (!_handoffs.acceptedSource(session, eventId)) return;
    if (userIndex >= 0 && userIndex < converseHistory.length) {
      final old = converseHistory[userIndex];
      if (old.role == 'user') {
        converseHistory[userIndex] = ChatMsg(
          role: old.role,
          text: old.text,
          eventId: eventId,
          note: old.note,
          grounded: old.grounded,
          utteranceId: old.utteranceId,
          windowIndex: old.windowIndex,
          windowRevision: old.windowRevision,
        );
      }
    }
    notifyListeners();
  }

  void appendHistory(AppView which, ChatMsg msg) {
    (which == AppView.character ? converseHistory : agentHistory).add(msg);
    notifyListeners();
  }

  /// Drops late audio: true when this chunk belongs to the live turn.
  bool audioIsLive(int nonce, int generationEpoch) =>
      nonce == turnNonce && generationEpoch == speechEpoch;

  void beginTurn(int generationEpoch) {
    turnNonce++;
    speechEpoch = generationEpoch;
  }

  /// Starts a new armed-listening voice clip with its own generation.
  /// Returns the voice nonce owning this clip's cleanup.
  int beginVoiceTurn(int generationEpoch) {
    voiceNonce++;
    voiceEpoch = generationEpoch;
    return voiceNonce;
  }

  /// Drops stale voice callbacks: true only for the live voice turn.
  bool voiceIsLive(int nonce, int generationEpoch) =>
      nonce == voiceNonce && generationEpoch == voiceEpoch;

  void recordApprovals(List<ApprovalRequest> next) {
    approvals = next;
    notifyListeners();
  }

  void removeApproval(String id) {
    approvals.removeWhere((a) => a.approvalId == id);
    notifyListeners();
  }

  void setTasks(List<AgentTask> next) {
    tasks = next;
    tasksStatusStale = false;
    notifyListeners();
  }

  void markTasksUnavailable() {
    if (tasksStatusStale) return;
    tasksStatusStale = true;
    notifyListeners();
  }

  /// Work presentation uses only native task lifecycle observations. Objective
  /// prose and completed tool receipts cannot establish a current specific tool.
  String get characterWorkActivity {
    if (!sessionAuthenticated || tasksStatusStale) return 'idle';
    if (tasks.any(
      (task) => const {
        'blocked',
        'awaiting_approval',
        'paused',
        'cancel_requested',
      }.contains(task.state),
    )) {
      return 'blocked';
    }
    if (tasks.any(
      (task) => const {
        'accepted',
        'queued',
        'running',
        'verifying',
      }.contains(task.state),
    )) {
      return 'working.generic';
    }
    return 'idle';
  }

  void setCommands(List<CommandDef>? next) {
    commands = next;
    commandsAvailable = next != null;
    notifyListeners();
  }
}

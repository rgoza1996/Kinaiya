/// Desktop host supervision, local pairing, and onboarding persistence bridge.
///
/// Only active on Windows desktop when explicitly injected into [KinaiyaApp].
/// Secrets (master owner token, device refresh token) never cross this API.
library;

import 'host_bridge_stub.dart'
    if (dart.library.io) 'host_bridge_native.dart'
    as impl;

class HostBridgeException implements Exception {
  const HostBridgeException(this.code, this.message);

  final String code;
  final String message;

  @override
  String toString() => 'HostBridgeException($code): $message';
}

class HostTopology {
  const HostTopology({
    required this.agent,
    required this.converse,
    required this.decisions,
    required this.mode,
  });

  factory HostTopology.fromMap(Map<Object?, Object?> map) {
    final agent = map['agent'] == true;
    final converse = map['converse'] == true;
    final decisions = map['decisions'] == true;
    final rawMode = map['mode'];
    final mode = rawMode is String && rawMode.isNotEmpty
        ? rawMode
        : _deriveMode(agent: agent, converse: converse, decisions: decisions);
    return HostTopology(
      agent: agent,
      converse: converse,
      decisions: decisions,
      mode: mode,
    );
  }

  final bool agent;
  final bool converse;
  final bool decisions;
  final String mode;

  static String _deriveMode({
    required bool agent,
    required bool converse,
    required bool decisions,
  }) {
    if (!agent && !converse && !decisions) return 'core';
    if (agent && !converse && !decisions) return 'agent';
    if (!agent && !converse && decisions) return 'decisions';
    if (agent && !converse && decisions) return 'agent-decisions';
    if (!agent && converse && decisions) return 'converse-decisions';
    return 'all';
  }
}

class HostPorts {
  const HostPorts({
    required this.session,
    this.agent,
    this.converse,
    this.decisions,
  });

  factory HostPorts.fromMap(Map<Object?, Object?> map) {
    int? optionalPort(String key) {
      final v = map[key];
      return v is int && v >= 1 && v <= 65535 ? v : null;
    }

    final session = optionalPort('session') ?? 8760;
    return HostPorts(
      session: session,
      agent: optionalPort('agent'),
      converse: optionalPort('converse'),
      decisions: optionalPort('decisions'),
    );
  }

  final int session;
  final int? agent;
  final int? converse;
  final int? decisions;
}

class HostProviderSummary {
  const HostProviderSummary({
    required this.role,
    required this.kind,
    required this.baseUrl,
    required this.model,
    required this.allowCloud,
    this.credentialEnv,
  });

  factory HostProviderSummary.fromMap(String role, Map<Object?, Object?> map) {
    final kind = map['kind'];
    final baseUrl = map['base_url'];
    final model = map['model'];
    final credEnv = map['credential_env'];
    return HostProviderSummary(
      role: role,
      kind: kind is String ? kind : '',
      baseUrl: baseUrl is String ? baseUrl : '',
      model: model is String ? model : '',
      allowCloud: map['allow_cloud'] == true,
      credentialEnv: credEnv is String && credEnv.isNotEmpty ? credEnv : null,
    );
  }

  final String role;
  final String kind;
  final String baseUrl;
  final String model;
  final bool allowCloud;
  final String? credentialEnv;
}

class HostInstallation {
  const HostInstallation({
    required this.installed,
    required this.configured,
    this.installRoot,
    this.layout = const <String, String>{},
    this.generation,
    required this.topology,
    required this.ports,
    this.workspace,
    this.providers = const <String, HostProviderSummary>{},
    required this.onboardingCompleted,
  });

  factory HostInstallation.fromMap(Map<Object?, Object?> map) {
    final layout = <String, String>{};
    final rawLayout = map['layout'];
    if (rawLayout is Map) {
      for (final entry in rawLayout.entries) {
        final k = entry.key;
        final v = entry.value;
        if (k is String && v is String) {
          layout[k] = v;
        }
      }
    }

    final rawTopo = map['topology'];
    final topology = rawTopo is Map
        ? HostTopology.fromMap(rawTopo)
        : const HostTopology(
            agent: true,
            converse: false,
            decisions: false,
            mode: 'agent',
          );

    final rawPorts = map['ports'];
    final ports = rawPorts is Map
        ? HostPorts.fromMap(rawPorts)
        : const HostPorts(session: 8760, agent: 8761);

    final providers = <String, HostProviderSummary>{};
    final rawProviders = map['providers'];
    if (rawProviders is Map) {
      for (final entry in rawProviders.entries) {
        final role = entry.key;
        final val = entry.value;
        if (role is String && val is Map) {
          providers[role] = HostProviderSummary.fromMap(role, val);
        }
      }
    }

    final installRoot = map['install_root'];
    final generation = map['generation'];
    final workspace = map['workspace'];
    return HostInstallation(
      installed: map['installed'] == true,
      configured: map['configured'] == true,
      installRoot: installRoot is String ? installRoot : null,
      layout: Map<String, String>.unmodifiable(layout),
      generation: generation is String ? generation : null,
      topology: topology,
      ports: ports,
      workspace: workspace is String ? workspace : null,
      providers: Map<String, HostProviderSummary>.unmodifiable(providers),
      onboardingCompleted: map['onboarding_completed'] == true,
    );
  }

  final bool installed;
  final bool configured;
  final String? installRoot;
  final Map<String, String> layout;
  final String? generation;
  final HostTopology topology;
  final HostPorts ports;
  final String? workspace;
  final Map<String, HostProviderSummary> providers;
  final bool onboardingCompleted;
}

class HostRuntimeStatus {
  const HostRuntimeStatus({
    required this.running,
    required this.ownedByDesktop,
    required this.externalOwner,
    this.portsReady = const <String, bool>{},
    this.lastError,
  });

  factory HostRuntimeStatus.fromMap(Map<Object?, Object?> map) {
    final ready = <String, bool>{};
    final rawReady = map['ports_ready'];
    if (rawReady is Map) {
      for (final entry in rawReady.entries) {
        final k = entry.key;
        final v = entry.value;
        if (k is String && v is bool) {
          ready[k] = v;
        }
      }
    }
    final lastError = map['last_error'];
    return HostRuntimeStatus(
      running: map['running'] == true,
      ownedByDesktop: map['owned_by_desktop'] == true,
      externalOwner: map['external_owner'] == true,
      portsReady: Map<String, bool>.unmodifiable(ready),
      lastError: lastError is String ? lastError : null,
    );
  }

  final bool running;
  final bool ownedByDesktop;
  final bool externalOwner;
  final Map<String, bool> portsReady;
  final String? lastError;
}

class HostStartResult {
  const HostStartResult({
    required this.running,
    required this.ownedByDesktop,
    required this.externalOwner,
    this.ports = const <String, int>{},
  });

  factory HostStartResult.fromMap(Map<Object?, Object?> map) {
    final ports = <String, int>{};
    final rawPorts = map['ports'];
    if (rawPorts is Map) {
      for (final entry in rawPorts.entries) {
        final k = entry.key;
        final v = entry.value;
        if (k is String && v is int) {
          ports[k] = v;
        }
      }
    }
    return HostStartResult(
      running: map['running'] == true,
      ownedByDesktop: map['owned_by_desktop'] == true,
      externalOwner: map['external_owner'] == true,
      ports: Map<String, int>.unmodifiable(ports),
    );
  }

  final bool running;
  final bool ownedByDesktop;
  final bool externalOwner;
  final Map<String, int> ports;
}

class HostPairResult {
  const HostPairResult({
    required this.paired,
    required this.deviceId,
    required this.sessionUrl,
    required this.agentUrl,
    required this.converseUrl,
    this.decisionsUrl,
  });

  factory HostPairResult.fromMap(Map<Object?, Object?> map) {
    final deviceId = map['device_id'];
    final sessionUrl = map['session_url'];
    final agentUrl = map['agent_url'];
    final converseUrl = map['converse_url'];
    if (deviceId is! String ||
        sessionUrl is! String ||
        agentUrl is! String ||
        converseUrl is! String) {
      throw const HostBridgeException(
        'invalid_response',
        'Incomplete pairing response from desktop host bridge.',
      );
    }
    final decisionsUrl = map['decisions_url'];
    return HostPairResult(
      paired: map['paired'] == true,
      deviceId: deviceId,
      sessionUrl: sessionUrl,
      agentUrl: agentUrl,
      converseUrl: converseUrl,
      decisionsUrl: decisionsUrl is String && decisionsUrl.isNotEmpty
          ? decisionsUrl
          : null,
    );
  }

  final bool paired;
  final String deviceId;
  final String sessionUrl;
  final String agentUrl;
  final String converseUrl;
  final String? decisionsUrl;
}

class HostPairingCode {
  const HostPairingCode({
    required this.pairingCode,
    required this.expiresAt,
    required this.sessionUrl,
  });

  factory HostPairingCode.fromMap(Map<Object?, Object?> map) {
    final code = (map['pairing_code'] as String? ?? '').trim();
    final session = (map['session_url'] as String? ?? '').trim();
    if (code.isEmpty || session.isEmpty) {
      throw const FormatException(
        'Pairing code payload must contain pairing_code and session_url.',
      );
    }
    return HostPairingCode(
      pairingCode: code,
      expiresAt: (map['expires_at'] as num?)?.toInt() ?? 0,
      sessionUrl: session,
    );
  }

  final String pairingCode;
  final int expiresAt;
  final String sessionUrl;
}

abstract interface class HostBridge {
  Future<HostInstallation> inspectInstallation();
  Future<HostRuntimeStatus> localHostStatus();
  Future<HostStartResult> startLocalHost({int timeoutMs = 15000});
  Future<bool> stopLocalHost();
  Future<HostPairResult> pairLocalDesktop();
  Future<HostPairingCode> issueOwnerPairingCode();
  Future<bool> completeOnboarding(bool completed);
  Future<bool> launchSetupWizard({String mode = 'wizard', String? section});
}

HostBridge? createDesktopHostBridge() => impl.createDesktopHostBridge();

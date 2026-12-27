import 'package:flutter/foundation.dart';

import '../config/connection.dart';
import '../config/host_bridge.dart';
import 'app_state.dart';

enum OnboardingPhase { checking, needsSetup, hostError, onboarding, ready }

enum VoicePipelineChoice { cascade, duplexExperimental, textOnly }

/// Coordinates Windows desktop host startup, zero-CLI loopback pairing,
/// and the guided 4-card user onboarding flow without racing [AppState].
class OnboardingController extends ChangeNotifier {
  OnboardingController({
    required this.hostBridge,
    required this.state,
    this.autoStart = true,
  });

  final HostBridge hostBridge;
  final AppState state;
  final bool autoStart;

  OnboardingPhase _phase = OnboardingPhase.checking;
  HostInstallation? _installation;
  HostStartResult? _hostStart;
  HostPairResult? _pairResult;
  VoicePipelineChoice _voicePipeline = VoicePipelineChoice.cascade;
  HostPairingCode? _phonePairingCode;
  bool _issuingPairingCode = false;
  String? _pairingCodeError;
  String? _errorMessage;
  int _step = 0;
  bool _busy = false;
  bool _readinessChecked = false;
  String? _readinessNote;
  bool _disposed = false;
  int _generation = 0;
  Future<void>? _initialization;

  OnboardingPhase get phase => _phase;
  HostInstallation? get installation => _installation;
  HostStartResult? get hostStart => _hostStart;
  HostPairResult? get pairResult => _pairResult;
  VoicePipelineChoice get voicePipeline => _voicePipeline;
  HostPairingCode? get phonePairingCode => _phonePairingCode;
  bool get issuingPairingCode => _issuingPairingCode;
  String? get pairingCodeError => _pairingCodeError;
  String? get errorMessage => _errorMessage;
  int get step => _step;
  bool get busy => _busy;
  bool get readinessChecked => _readinessChecked;
  String? get readinessNote => _readinessNote;
  bool get showOverlay => _phase != OnboardingPhase.ready;

  void _notify() {
    if (!_disposed) notifyListeners();
  }

  Future<void> initialize() => _initialization ??= _runInitialize();

  Future<void> retry() {
    _initialization = null;
    return initialize();
  }

  Future<void> _runInitialize() async {
    final gen = ++_generation;
    _phase = OnboardingPhase.checking;
    _errorMessage = null;
    _busy = true;
    _notify();

    try {
      final insp = await hostBridge.inspectInstallation();
      if (_disposed || gen != _generation) return;
      _installation = insp;

      if (!insp.installed || !insp.configured) {
        _busy = false;
        _phase = OnboardingPhase.needsSetup;
        _notify();
        return;
      }

      if (autoStart) {
        final started = await hostBridge.startLocalHost();
        if (_disposed || gen != _generation) return;
        _hostStart = started;

        if (!(state.connected && state.sessionAuthenticated)) {
          final pairing = state.devicePairing;
          var signedIn = false;
          if (pairing != null) {
            try {
              final existing = await pairing.signIn();
              if (_disposed || gen != _generation) return;
              signedIn = await state.attemptLocalSignIn(
                exchange: () async => existing,
              );
            } on LocalSignInException {
              // Not yet paired or stale proof: proceed to zero-CLI pairing.
            }
          }
          if (!signedIn) {
            final pair = await hostBridge.pairLocalDesktop();
            if (_disposed || gen != _generation) return;
            _pairResult = pair;
            await state.attemptLocalSignIn();
          }
        }
      }

      if (_disposed || gen != _generation) return;
      _busy = false;
      _voicePipeline = insp.topology.converse
          ? VoicePipelineChoice.cascade
          : VoicePipelineChoice.textOnly;
      if (insp.onboardingCompleted) {
        _phase = OnboardingPhase.ready;
      } else {
        _step = 0;
        _phase = OnboardingPhase.onboarding;
      }
      _notify();
    } on HostBridgeException catch (error) {
      if (_disposed || gen != _generation) return;
      _busy = false;
      _errorMessage = error.message;
      _phase = OnboardingPhase.hostError;
      _notify();
    } catch (_) {
      if (_disposed || gen != _generation) return;
      _busy = false;
      _errorMessage = 'Could not inspect or start the local Kinaiya host.';
      _phase = OnboardingPhase.hostError;
      _notify();
    }
  }

  void goToStep(int index) {
    final clamped = index.clamp(0, 3);
    if (_step == clamped) return;
    _step = clamped;
    _notify();
  }

  void nextStep() {
    if (_step < 3) {
      _step++;
      _notify();
    }
  }

  void previousStep() {
    if (_step > 0) {
      _step--;
      _notify();
    }
  }

  void selectVoicePipeline(VoicePipelineChoice choice) {
    if (_voicePipeline == choice) return;
    _voicePipeline = choice;
    _notify();
  }

  Future<HostPairingCode?> issuePhonePairingCode() async {
    if (_issuingPairingCode) return _phonePairingCode;
    _issuingPairingCode = true;
    _pairingCodeError = null;
    _notify();
    try {
      final code = await hostBridge.issueOwnerPairingCode();
      if (_disposed) return null;
      _phonePairingCode = code;
      return code;
    } on HostBridgeException catch (error) {
      if (!_disposed) _pairingCodeError = error.message;
      return null;
    } catch (_) {
      if (!_disposed) {
        _pairingCodeError = 'Could not generate a phone pairing code.';
      }
      return null;
    } finally {
      if (!_disposed) {
        _issuingPairingCode = false;
        _notify();
      }
    }
  }

  Future<bool> launchSetupWizard({
    String mode = 'wizard',
    String? section,
  }) async {
    _errorMessage = null;
    _notify();
    try {
      return await hostBridge.launchSetupWizard(mode: mode, section: section);
    } on HostBridgeException catch (error) {
      _errorMessage = error.message;
      _notify();
      return false;
    } catch (_) {
      _errorMessage = 'Could not launch the Kinaiya Setup Wizard.';
      _notify();
      return false;
    }
  }

  void useRemoteHost() {
    _phase = OnboardingPhase.ready;
    _notify();
  }

  void dismissForNow() {
    _phase = OnboardingPhase.ready;
    _notify();
  }

  Future<void> reopenOnboarding({int initialStep = 0}) async {
    _step = initialStep.clamp(0, 3);
    _phase = OnboardingPhase.onboarding;
    _errorMessage = null;
    _notify();
    try {
      final insp = await hostBridge.inspectInstallation();
      if (!_disposed) {
        _installation = insp;
        _notify();
      }
    } catch (_) {
      // Keep cached inspection if refresh fails.
    }
  }

  Future<void> completeOnboarding() async {
    if (_busy) return;
    _busy = true;
    _errorMessage = null;
    _notify();
    try {
      final saved = await hostBridge.completeOnboarding(true);
      if (_disposed) return;
      if (!saved) {
        _errorMessage = 'Could not save desktop onboarding completion.';
      } else {
        final prev = _installation;
        if (prev != null) {
          _installation = HostInstallation(
            installed: prev.installed,
            configured: prev.configured,
            installRoot: prev.installRoot,
            layout: prev.layout,
            generation: prev.generation,
            topology: prev.topology,
            ports: prev.ports,
            workspace: prev.workspace,
            providers: prev.providers,
            onboardingCompleted: true,
          );
        }
        _phase = OnboardingPhase.ready;
      }
    } on HostBridgeException catch (error) {
      if (!_disposed) _errorMessage = error.message;
    } catch (_) {
      if (!_disposed) {
        _errorMessage = 'Could not save desktop onboarding completion.';
      }
    } finally {
      if (!_disposed) {
        _busy = false;
        _notify();
      }
    }
  }

  Future<void> checkReadiness() async {
    if (_busy) return;
    _busy = true;
    _notify();
    try {
      final status = await hostBridge.localHostStatus();
      if (_disposed) return;
      if (state.client != null) {
        await state.revalidateAgentInference();
        await state.revalidateConverseInference(invalidate: false);
        await state.refreshDecisionsModelOptions();
      }
      if (_disposed) return;
      final sessionReady =
          status.portsReady['session'] == true && state.sessionAuthenticated;
      final agentReady = status.portsReady['agent'] == true;
      final converseReady = status.portsReady['converse'] == true;
      if (!status.running && !state.connected) {
        _readinessNote =
            'Host not running yet. Configured providers have not been tested.';
      } else {
        final parts = <String>[
          'Session ${sessionReady ? 'authenticated' : 'reachable'}',
          if (_installation?.topology.agent ?? true)
            'Agent ${agentReady ? 'reachable' : 'unreachable'}',
          if (_installation?.topology.converse ?? false)
            'Converse ${converseReady ? 'reachable' : 'unreachable'}',
        ];
        _readinessNote =
            'Metadata verified (${parts.join(' · ')}). Model inference is not pre-run.';
      }
      _readinessChecked = true;
    } catch (_) {
      if (!_disposed) {
        _readinessNote =
            'Could not verify host readiness; configured providers remain untested.';
        _readinessChecked = true;
      }
    } finally {
      if (!_disposed) {
        _busy = false;
        _notify();
      }
    }
  }

  @override
  void dispose() {
    _disposed = true;
    super.dispose();
  }
}

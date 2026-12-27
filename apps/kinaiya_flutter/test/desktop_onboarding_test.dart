// Desktop HostBridge & guided onboarding tests (SPEC §5.2, §5.3, §6).
//
// Command:
//   flutter test --no-pub test/desktop_onboarding_test.dart
//
// Fixture provenance:
//   Uses deterministic offline synthetic state (`AppState`, `StageAudio`,
//   `PresentationController`, and mocked `dev.kinaiya/host_bridge_v1` channel
//   / `HostBridge`). Performs zero live network calls, zero process launches,
//   and zero automatic microphone activations.

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:kinaiya_flutter/app.dart';
import 'package:kinaiya_flutter/config/host_bridge.dart';
import 'package:kinaiya_flutter/config/host_bridge_native.dart';
import 'package:kinaiya_flutter/presentation/controller.dart';
import 'package:kinaiya_flutter/state/app_state.dart';
import 'package:kinaiya_flutter/ui/onboarding_flow.dart';

import 'converse_stage_test.dart' show StageAudio;
import 'settings_navigation_test.dart' show NavigationStorage, routePump;

const _hostBridgeChannel = MethodChannel('dev.kinaiya/host_bridge_v1');

class _FakeHostBridge implements HostBridge {
  _FakeHostBridge({
    required this.installed,
    required this.configured,
    this.onboardingCompleted = false,
    this.hostRunning = false,
    this.ownedByDesktop = true,
    this.externalOwner = false,
    this.startError,
  });

  bool installed;
  bool configured;
  bool onboardingCompleted;
  bool hostRunning;
  bool ownedByDesktop;
  bool externalOwner;
  String? startError;

  final List<String> calls = <String>[];
  String? lastWizardMode;
  String? lastWizardSection;
  bool? lastCompletedValue;

  @override
  Future<HostInstallation> inspectInstallation() async {
    calls.add('inspectInstallation');
    return HostInstallation(
      installed: installed,
      configured: configured,
      installRoot: r'C:\Users\Alice\AppData\Local\Kinaiya\install',
      layout: const <String, String>{
        'install': r'C:\Users\Alice\AppData\Local\Kinaiya\install',
        'data': r'C:\Users\Alice\AppData\Local\Kinaiya\data',
        'config': r'C:\Users\Alice\AppData\Local\Kinaiya\config\config.json',
        'workspace': r'C:\Users\Alice\Kinaiya Workspace',
      },
      generation: '0123456789abcdef0123456789abcdef',
      topology: const HostTopology(
        agent: true,
        converse: true,
        decisions: true,
        mode: 'all',
      ),
      ports: const HostPorts(
        session: 8760,
        agent: 8761,
        converse: 8762,
        decisions: 8763,
      ),
      workspace: r'C:\Users\Alice\Kinaiya Workspace',
      providers: const <String, HostProviderSummary>{
        'agent': HostProviderSummary(
          role: 'agent',
          kind: 'lmstudio',
          baseUrl: 'http://127.0.0.1:1234',
          model: 'qwen2.5-7b-instruct',
          allowCloud: false,
        ),
      },
      onboardingCompleted: onboardingCompleted,
    );
  }

  @override
  Future<HostRuntimeStatus> localHostStatus() async {
    calls.add('localHostStatus');
    return HostRuntimeStatus(
      running: hostRunning,
      ownedByDesktop: ownedByDesktop,
      externalOwner: externalOwner,
      portsReady: <String, bool>{
        'session': hostRunning,
        'agent': hostRunning,
        'converse': hostRunning,
        'decisions': hostRunning,
      },
      lastError: startError,
    );
  }

  @override
  Future<HostStartResult> startLocalHost({int timeoutMs = 15000}) async {
    calls.add('startLocalHost');
    if (startError != null) {
      throw HostBridgeException('host_start_failed', startError!);
    }
    hostRunning = true;
    return HostStartResult(
      running: true,
      ownedByDesktop: ownedByDesktop,
      externalOwner: externalOwner,
      ports: const <String, int>{
        'session': 8760,
        'agent': 8761,
        'converse': 8762,
        'decisions': 8763,
      },
    );
  }

  @override
  Future<bool> stopLocalHost() async {
    calls.add('stopLocalHost');
    if (ownedByDesktop && !externalOwner) {
      hostRunning = false;
    }
    return true;
  }

  @override
  Future<HostPairResult> pairLocalDesktop() async {
    calls.add('pairLocalDesktop');
    return const HostPairResult(
      paired: true,
      deviceId: 'dev-win-01',
      sessionUrl: 'http://127.0.0.1:8760',
      agentUrl: 'http://127.0.0.1:8761',
      converseUrl: 'http://127.0.0.1:8762',
      decisionsUrl: 'http://127.0.0.1:8763',
    );
  }

  @override
  Future<HostPairingCode> issueOwnerPairingCode() async {
    calls.add('issueOwnerPairingCode');
    return const HostPairingCode(
      pairingCode: 'AB23-CD45',
      expiresAt: 9999999999,
      sessionUrl: 'http://127.0.0.1:8760',
    );
  }

  @override
  Future<bool> completeOnboarding(bool completed) async {
    calls.add('completeOnboarding');
    lastCompletedValue = completed;
    onboardingCompleted = completed;
    return onboardingCompleted;
  }

  @override
  Future<bool> launchSetupWizard({
    String mode = 'wizard',
    String? section,
  }) async {
    calls.add('launchSetupWizard');
    lastWizardMode = mode;
    lastWizardSection = section;
    return true;
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;

  tearDown(() {
    debugDefaultTargetPlatformOverride = null;
    messenger.setMockMethodCallHandler(_hostBridgeChannel, null);
  });

  group('dev.kinaiya/host_bridge_v1 MethodChannel contract', () {
    test(
      'invokes inspectInstallation, startLocalHost, pairLocalDesktop, '
      'completeOnboarding, and launchSetupWizard',
      () async {
        debugDefaultTargetPlatformOverride = TargetPlatform.windows;
        final recorded = <MethodCall>[];
        messenger.setMockMethodCallHandler(_hostBridgeChannel, (call) async {
          recorded.add(call);
          return switch (call.method) {
            'inspectInstallation' => <String, Object?>{
              'installed': true,
              'configured': true,
              'install_root': r'C:\Users\Alice\AppData\Local\Kinaiya\install',
              'layout': <String, Object?>{
                'install': r'C:\Users\Alice\AppData\Local\Kinaiya\install',
                'data': r'C:\Users\Alice\AppData\Local\Kinaiya\data',
              },
              'generation': '0123456789abcdef0123456789abcdef',
              'topology': <String, Object?>{
                'agent': true,
                'converse': false,
                'decisions': false,
                'mode': 'agent',
              },
              'ports': <String, Object?>{'session': 8760, 'agent': 8761},
              'workspace': r'C:\Users\Alice\Kinaiya Workspace',
              'providers': <String, Object?>{
                'agent': <String, Object?>{
                  'kind': 'lmstudio',
                  'base_url': 'http://127.0.0.1:1234',
                  'model': 'qwen',
                  'allow_cloud': false,
                },
              },
              'onboarding_completed': false,
            },
            'localHostStatus' => <String, Object?>{
              'running': false,
              'owned_by_desktop': false,
              'external_owner': false,
              'ports_ready': <String, Object?>{
                'session': false,
                'agent': false,
              },
              'last_error': null,
            },
            'startLocalHost' => <String, Object?>{
              'running': true,
              'owned_by_desktop': true,
              'external_owner': false,
              'ports': <String, Object?>{'session': 8760, 'agent': 8761},
            },
            'pairLocalDesktop' => <String, Object?>{
              'paired': true,
              'device_id': 'dev-1',
              'session_url': 'http://127.0.0.1:8760',
              'agent_url': 'http://127.0.0.1:8761',
              'converse_url': 'http://127.0.0.1:8762',
              'decisions_url': null,
            },
            'issueOwnerPairingCode' => <String, Object?>{
              'pairing_code': 'AB23-CD45',
              'expires_at': 9999999999,
              'session_url': 'http://127.0.0.1:8760',
            },
            'completeOnboarding' => <String, Object?>{'completed': true},
            'launchSetupWizard' => <String, Object?>{'launched': true},
            'stopLocalHost' => <String, Object?>{'stopped': true},
            _ => null,
          };
        });

        const bridge = NativeHostBridge();
        final info = await bridge.inspectInstallation();
        expect(info.installed, isTrue);
        expect(info.configured, isTrue);
        expect(info.onboardingCompleted, isFalse);
        expect(info.topology.mode, 'agent');
        expect(info.ports.session, 8760);
        expect(info.providers['agent']?.kind, 'lmstudio');

        final status = await bridge.localHostStatus();
        expect(status.running, isFalse);

        final started = await bridge.startLocalHost(timeoutMs: 5000);
        expect(started.running, isTrue);
        expect(started.ownedByDesktop, isTrue);
        expect(started.ports['session'], 8760);

        final paired = await bridge.pairLocalDesktop();
        expect(paired.paired, isTrue);
        expect(paired.converseUrl, isNotEmpty);

        final pairingCode = await bridge.issueOwnerPairingCode();
        expect(pairingCode.pairingCode, 'AB23-CD45');
        expect(pairingCode.sessionUrl, 'http://127.0.0.1:8760');

        expect(await bridge.completeOnboarding(true), isTrue);
        expect(
          await bridge.launchSetupWizard(mode: 'wizard', section: 'model'),
          isTrue,
        );
        expect(await bridge.stopLocalHost(), isTrue);

        expect(
          recorded.map((c) => c.method),
          <String>[
            'inspectInstallation',
            'localHostStatus',
            'startLocalHost',
            'pairLocalDesktop',
            'issueOwnerPairingCode',
            'completeOnboarding',
            'launchSetupWizard',
            'stopLocalHost',
          ],
        );
      },
    );
  });

  group('KinaiyaApp desktop onboarding coordination', () {
    testWidgets(
      'without hostBridge, KinaiyaApp preserves non-onboarding Home behavior',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(1280, 800));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        final state = AppState()
          ..connected = false
          ..sessionAuthenticated = false;
        final audio = StageAudio();
        final presentation = PresentationController(
          storage: NavigationStorage(),
        );
        await tester.runAsync(presentation.initialize);

        await tester.pumpWidget(
          KinaiyaApp(state: state, audio: audio, presentation: presentation),
        );
        await routePump(tester);

        expect(find.byType(OnboardingFlow), findsNothing);
        expect(find.byKey(const ValueKey('home-setup')), findsOneWidget);
        expect(audio.arms, 0);
        expect(audio.recordStarts, 0);

        await tester.pumpWidget(const SizedBox.shrink());
        state.dispose();
        presentation.dispose();
      },
    );

    testWidgets(
      'unconfigured installation prompts to run setup wizard without '
      'auto-arming mic',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(1280, 800));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        final bridge = _FakeHostBridge(
          installed: true,
          configured: false,
          onboardingCompleted: false,
        );
        final state = AppState()
          ..connected = false
          ..sessionAuthenticated = false;
        final audio = StageAudio();
        final presentation = PresentationController(
          storage: NavigationStorage(),
        );
        await tester.runAsync(presentation.initialize);

        await tester.pumpWidget(
          KinaiyaApp(
            state: state,
            audio: audio,
            presentation: presentation,
            hostBridge: bridge,
          ),
        );
        await routePump(tester);

        expect(
          find.byKey(const ValueKey('desktop-onboarding-overlay')),
          findsOneWidget,
        );
        expect(
          find.byKey(const ValueKey('onboarding-needs-setup')),
          findsOneWidget,
        );
        expect(bridge.calls, contains('inspectInstallation'));
        expect(bridge.calls, isNot(contains('pairLocalDesktop')));

        final runWizardBtn = find.byKey(
          const ValueKey('onboarding-run-setup-wizard'),
        );
        expect(runWizardBtn, findsOneWidget);
        await tester.tap(runWizardBtn);
        await routePump(tester);
        expect(bridge.calls, contains('launchSetupWizard'));

        // Zero automatic mic arming or recording
        expect(audio.arms, 0);
        expect(audio.recordStarts, 0);
        expect(tester.takeException(), isNull);

        await tester.pumpWidget(const SizedBox.shrink());
        state.dispose();
        presentation.dispose();
      },
    );

    testWidgets(
      'configured installation runs startLocalHost + pairLocalDesktop and '
      'completes onboarding without auto-arming mic',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(1280, 800));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        final bridge = _FakeHostBridge(
          installed: true,
          configured: true,
          onboardingCompleted: false,
        );
        final state = AppState()
          ..connected = false
          ..sessionAuthenticated = false;
        final audio = StageAudio();
        final presentation = PresentationController(
          storage: NavigationStorage(),
        );
        await tester.runAsync(presentation.initialize);

        await tester.pumpWidget(
          KinaiyaApp(
            state: state,
            audio: audio,
            presentation: presentation,
            hostBridge: bridge,
          ),
        );
        await routePump(tester);

        expect(
          find.byKey(const ValueKey('desktop-onboarding-overlay')),
          findsOneWidget,
        );
        expect(bridge.calls, contains('inspectInstallation'));
        expect(bridge.calls, contains('startLocalHost'));
        expect(bridge.calls, contains('pairLocalDesktop'));

        // Step through guided onboarding cards 0 -> 1 -> 2 -> 3 -> Finish
        for (var step = 0; step < 3; step++) {
          final nextBtn = find.byKey(const ValueKey('onboarding-next'));
          expect(nextBtn, findsOneWidget);
          await tester.ensureVisible(nextBtn);
          await tester.tap(nextBtn);
          await routePump(tester);
        }

        final finishBtn = find.byKey(const ValueKey('onboarding-finish'));
        expect(finishBtn, findsOneWidget);
        await tester.ensureVisible(finishBtn);
        await tester.tap(finishBtn);
        await routePump(tester);

        expect(bridge.lastCompletedValue, isTrue);
        expect(
          find.byKey(const ValueKey('desktop-onboarding-overlay')),
          findsNothing,
        );
        expect(audio.arms, 0);
        expect(audio.recordStarts, 0);
        expect(tester.takeException(), isNull);

        await tester.pumpWidget(const SizedBox.shrink());
        state.dispose();
        presentation.dispose();
      },
    );

    testWidgets(
      'host start failure surfaces onboarding-host-error without false '
      'ready claim',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(1280, 800));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        final bridge = _FakeHostBridge(
          installed: true,
          configured: true,
          onboardingCompleted: false,
          startError: 'Port 8760 failed health check',
        );
        final state = AppState()
          ..connected = false
          ..sessionAuthenticated = false;
        final audio = StageAudio();
        final presentation = PresentationController(
          storage: NavigationStorage(),
        );
        await tester.runAsync(presentation.initialize);

        await tester.pumpWidget(
          KinaiyaApp(
            state: state,
            audio: audio,
            presentation: presentation,
            hostBridge: bridge,
          ),
        );
        await routePump(tester);

        expect(
          find.byKey(const ValueKey('onboarding-host-error')),
          findsOneWidget,
        );
        expect(
          find.textContaining('Port 8760 failed health check'),
          findsOneWidget,
        );
        expect(bridge.calls, isNot(contains('pairLocalDesktop')));
        expect(audio.arms, 0);
        expect(audio.recordStarts, 0);
        expect(tester.takeException(), isNull);

        await tester.pumpWidget(const SizedBox.shrink());
        state.dispose();
        presentation.dispose();
      },
    );

    testWidgets(
      'Step 1 voice pipeline options and Step 3 phone pairing code UI work '
      'without auto-arming mic',
      (tester) async {
        await tester.binding.setSurfaceSize(const Size(1280, 900));
        addTearDown(() => tester.binding.setSurfaceSize(null));

        final bridge = _FakeHostBridge(
          installed: true,
          configured: true,
          onboardingCompleted: false,
        );
        final state = AppState()
          ..connected = false
          ..sessionAuthenticated = false;
        final audio = StageAudio();
        final presentation = PresentationController(
          storage: NavigationStorage(),
        );
        await tester.runAsync(presentation.initialize);

        await tester.pumpWidget(
          KinaiyaApp(
            state: state,
            audio: audio,
            presentation: presentation,
            hostBridge: bridge,
          ),
        );
        await routePump(tester);

        // Advance Step 0 -> Step 1 and verify Voice Pipeline options
        final nextBtn = find.byKey(const ValueKey('onboarding-next'));
        await tester.ensureVisible(nextBtn);
        await tester.tap(nextBtn);
        await routePump(tester);

        expect(find.text('Cascade / Modular'), findsOneWidget);
        expect(
          find.text('Duplex / Native Audio (Experimental)'),
          findsOneWidget,
        );
        expect(find.text('Text-only'), findsOneWidget);

        // Advance Step 1 -> Step 2 -> Step 3
        for (var i = 0; i < 2; i++) {
          final next = find.byKey(const ValueKey('onboarding-next'));
          await tester.ensureVisible(next);
          await tester.tap(next);
          await routePump(tester);
        }

        // Verify Step 3 Phone Companion pairing code and skip controls
        expect(
          find.byKey(const ValueKey('onboarding-phone-companion')),
          findsOneWidget,
        );
        final genBtn = find.byKey(
          const ValueKey('onboarding-generate-pairing-code'),
        );
        expect(genBtn, findsOneWidget);
        await tester.ensureVisible(genBtn);
        await tester.tap(genBtn);
        await routePump(tester);

        expect(bridge.calls, contains('issueOwnerPairingCode'));
        final codeFinder = find.byKey(
          const ValueKey('onboarding-pairing-code-value'),
        );
        expect(codeFinder, findsOneWidget);
        expect(
          find.descendant(of: codeFinder, matching: find.text('AB23-CD45')),
          findsOneWidget,
        );

        final skipPhoneBtn = find.byKey(
          const ValueKey('onboarding-skip-phone-pairing'),
        );
        expect(skipPhoneBtn, findsOneWidget);
        await tester.ensureVisible(skipPhoneBtn);
        await tester.tap(skipPhoneBtn);
        await routePump(tester);
        expect(
          find.text('Phone pairing skipped — pair anytime in Options.'),
          findsOneWidget,
        );

        expect(audio.arms, 0);
        expect(audio.recordStarts, 0);
        expect(tester.takeException(), isNull);

        await tester.pumpWidget(const SizedBox.shrink());
        state.dispose();
        presentation.dispose();
      },
    );
  });
}

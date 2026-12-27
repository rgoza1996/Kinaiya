import 'dart:async';

import 'package:flutter/material.dart';

import '../audio/speech_audio.dart';
import '../config/host_bridge.dart';
import '../config/options_navigation.dart';
import '../presentation/controller.dart';
import '../state/onboarding_controller.dart';
import 'design_tokens.dart';
import 'home_sprite_sheet.dart';

/// Guided 4-step Moonlit Windows desktop onboarding experience.
class OnboardingFlow extends StatefulWidget {
  const OnboardingFlow({
    super.key,
    required this.controller,
    required this.presentation,
    this.audio,
    required this.onOpenOptions,
    required this.onRemoteConnect,
  });

  final OnboardingController controller;
  final PresentationController presentation;
  final SpeechAudio? audio;
  final void Function(OptionsPage page) onOpenOptions;
  final VoidCallback onRemoteConnect;

  @override
  State<OnboardingFlow> createState() => _OnboardingFlowState();
}

class _OnboardingFlowState extends State<OnboardingFlow> {
  static const Color _glassCardBg = Color.fromRGBO(11, 27, 46, 0.88);
  static const String _seatedAsset =
      'assets/character/kinaiya-seated-idle-v2.png';
  static const String _mascotAsset = 'assets/mascot/kinaiya-mascot.png';

  List<AudioInputDevice> _inputs = const <AudioInputDevice>[];
  List<AudioOutputDevice> _outputs = const <AudioOutputDevice>[];
  bool _audioBusy = false;
  bool _micTesting = false;
  String? _audioNotice;
  bool _audioLoadedOnce = false;
  bool _phoneStepSkipped = false;

  @override
  void initState() {
    super.initState();
    widget.controller.addListener(_onControllerChanged);
  }

  @override
  void didUpdateWidget(covariant OnboardingFlow oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (!identical(oldWidget.controller, widget.controller)) {
      oldWidget.controller.removeListener(_onControllerChanged);
      widget.controller.addListener(_onControllerChanged);
    }
  }

  @override
  void dispose() {
    widget.controller.removeListener(_onControllerChanged);
    super.dispose();
  }

  void _onControllerChanged() {
    if (!mounted) return;
    if (widget.controller.phase == OnboardingPhase.onboarding &&
        widget.controller.step == 2 &&
        !_audioLoadedOnce) {
      _audioLoadedOnce = true;
      unawaited(_refreshAudioDevices());
    }
    setState(() {});
  }

  AudioInputSelection? get _inputAudio => widget.audio is AudioInputSelection
      ? widget.audio as AudioInputSelection
      : null;

  AudioOutputSelection? get _outputAudio => widget.audio is AudioOutputSelection
      ? widget.audio as AudioOutputSelection
      : null;

  Future<void> _refreshAudioDevices() async {
    final audio = widget.audio;
    if (audio == null || _audioBusy) return;
    setState(() {
      _audioBusy = true;
      _audioNotice = null;
    });
    try {
      final inputAudio = _inputAudio;
      final outputAudio = _outputAudio;
      final inputs = inputAudio != null
          ? await inputAudio.audioInputs()
          : const <AudioInputDevice>[];
      final outputs = outputAudio != null
          ? await outputAudio.audioOutputs()
          : const <AudioOutputDevice>[];
      if (!mounted) return;
      setState(() {
        _inputs = inputs;
        _outputs = outputs;
      });
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _audioNotice =
            'Audio devices could not be enumerated. '
            'You can configure them later in Options.';
      });
    } finally {
      if (mounted) setState(() => _audioBusy = false);
    }
  }

  Future<void> _selectInput(String id) async {
    final audio = _inputAudio;
    if (audio == null || _audioBusy) return;
    setState(() => _audioBusy = true);
    try {
      final status = await audio.selectAudioInput(id);
      final refreshed = await audio.audioInputs();
      if (!mounted) return;
      setState(() {
        _inputs = refreshed;
        _audioNotice = status == 'selected'
            ? 'Input device selected for this session.'
            : 'Selected input could not be confirmed ($status).';
      });
    } catch (_) {
      if (!mounted) return;
      setState(() => _audioNotice = 'Input device selection failed.');
    } finally {
      if (mounted) setState(() => _audioBusy = false);
    }
  }

  Future<void> _selectOutput(String id) async {
    final audio = _outputAudio;
    if (audio == null || _audioBusy) return;
    setState(() => _audioBusy = true);
    try {
      final status = await audio.selectAudioOutput(id);
      final refreshed = await audio.audioOutputs();
      if (!mounted) return;
      setState(() {
        _outputs = refreshed;
        _audioNotice = status == 'selected'
            ? 'Output device selected for this session.'
            : 'Selected output could not be confirmed ($status).';
      });
    } catch (_) {
      if (!mounted) return;
      setState(() => _audioNotice = 'Output device selection failed.');
    } finally {
      if (mounted) setState(() => _audioBusy = false);
    }
  }

  /// Explicit user-triggered short microphone check. Never auto-arms.
  Future<void> _testMicrophone() async {
    final audio = widget.audio;
    if (audio == null || _micTesting) return;
    setState(() {
      _micTesting = true;
      _audioNotice = 'Checking microphone input…';
    });
    var armed = false;
    try {
      final avail = await audio.availableMic;
      if (!avail) {
        if (mounted) {
          setState(() => _audioNotice = 'No microphone device available.');
        }
        return;
      }
      final armStatus = await audio.startArmed();
      if (armStatus != 'armed') {
        if (mounted) {
          setState(
            () => _audioNotice = 'Microphone could not be armed ($armStatus).',
          );
        }
        return;
      }
      armed = true;
      await audio.beginClip();
      await Future<void>.delayed(const Duration(milliseconds: 800));
      final clip = await audio.finishClip();
      if (!mounted) return;
      setState(() {
        _audioNotice = clip != null && clip.bytes.isNotEmpty
            ? 'Microphone check succeeded '
                  '(${clip.bytes.length} bytes captured).'
            : 'Microphone armed and checked (no speech audio captured).';
      });
    } catch (_) {
      if (mounted) {
        setState(() => _audioNotice = 'Microphone check failed.');
      }
    } finally {
      if (armed) {
        try {
          await audio.stopArmed();
        } catch (_) {
          // Best-effort disarm.
        }
      }
      if (mounted) setState(() => _micTesting = false);
    }
  }

  Widget _moonlitSurface({
    Key? key,
    required Widget child,
    EdgeInsetsGeometry padding = const EdgeInsets.all(16),
    Color? color,
    Color? borderColor,
  }) => Container(
    key: key,
    padding: padding,
    decoration: BoxDecoration(
      color: color ?? KinaiyaDesign.raised.withValues(alpha: 0.84),
      borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
      border: Border.all(color: borderColor ?? KinaiyaDesign.stroke),
    ),
    child: Material(type: MaterialType.transparency, child: child),
  );

  Widget _semanticBadge(
    BuildContext context, {
    Key? key,
    required SemanticStateVariant variant,
    required String text,
  }) {
    final style = KinaiyaDesign.semanticState(context, variant);
    final roles = KinaiyaDesign.textRoles(context);
    return Semantics(
      label: style.accessibleLabel(text),
      child: Container(
        key: key,
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
        decoration: BoxDecoration(
          color: style.background,
          borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
          border: Border.all(color: style.border),
        ),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(style.icon, size: 18, color: style.tone),
            const SizedBox(width: 8),
            Flexible(
              child: Text(
                text,
                style: roles.supportingText.copyWith(color: style.foreground),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildCompanionShowcase(
    BuildContext context,
    OnboardingController ctrl,
    bool motionOff, {
    required bool compact,
  }) {
    final roles = KinaiyaDesign.textRoles(context);
    final spriteHeight = compact ? 108.0 : 186.0;
    final spriteWidth = compact ? 162.0 : 279.0;
    final caption = switch (ctrl.phase) {
      OnboardingPhase.checking => 'Preparing your moonlit desk…',
      OnboardingPhase.needsSetup => 'Waiting for local host setup',
      OnboardingPhase.hostError => 'Host check paused',
      OnboardingPhase.onboarding => switch (ctrl.step) {
        0 => 'Local roles and workspace ready',
        1 => 'Voice pipeline and model providers',
        2 => 'Motion and WASAPI audio devices',
        _ => 'Companion pairing and launch',
      },
      OnboardingPhase.ready => 'Ready',
    };

    return Container(
      padding: EdgeInsets.all(compact ? 14 : 20),
      decoration: BoxDecoration(
        color: _glassCardBg,
        borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
        border: Border.all(color: KinaiyaDesign.stroke),
        boxShadow: [
          BoxShadow(
            color: Colors.black.withValues(alpha: 0.42),
            blurRadius: 28,
            offset: const Offset(0, 12),
          ),
        ],
      ),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Container(
            padding: const EdgeInsets.all(10),
            decoration: BoxDecoration(
              gradient: RadialGradient(
                colors: [
                  KinaiyaDesign.blue.withValues(alpha: 0.24),
                  KinaiyaDesign.background.withValues(alpha: 0.72),
                ],
                radius: 0.9,
              ),
              borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
              border: Border.all(color: KinaiyaDesign.stroke),
            ),
            child: ExcludeSemantics(
              child: SizedBox(
                width: spriteWidth,
                height: spriteHeight,
                child: Stack(
                  alignment: Alignment.center,
                  children: [
                    Image.asset(
                      _mascotAsset,
                      width: compact ? 52 : 76,
                      height: compact ? 52 : 76,
                      fit: BoxFit.contain,
                      errorBuilder: (_, _, _) => const Icon(
                        Icons.auto_awesome,
                        color: KinaiyaDesign.cyan,
                        size: 36,
                      ),
                    ),
                    HomeSpriteSheet(asset: _seatedAsset, animate: !motionOff),
                  ],
                ),
              ),
            ),
          ),
          const SizedBox(height: 12),
          Text(
            'Kinaiya Companion',
            style: roles.sectionTitle.copyWith(
              color: KinaiyaDesign.text,
              fontFamily: KinaiyaDesign.fontFamily,
            ),
          ),
          const SizedBox(height: 4),
          Text(
            caption,
            textAlign: TextAlign.center,
            style: roles.supportingText.copyWith(
              color: KinaiyaDesign.cyan,
              fontFamily: KinaiyaDesign.fontFamily,
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildGlassHeader(BuildContext context, OnboardingController ctrl) {
    final roles = KinaiyaDesign.textRoles(context);
    final subtitle = switch (ctrl.phase) {
      OnboardingPhase.checking => 'Preparing local workspace',
      OnboardingPhase.needsSetup => 'Host setup required',
      OnboardingPhase.hostError => 'Host attention needed',
      OnboardingPhase.onboarding =>
        'Desktop onboarding · Step ${ctrl.step + 1} of 4',
      OnboardingPhase.ready => 'Workspace ready',
    };
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 22, vertical: 16),
      decoration: BoxDecoration(
        color: KinaiyaDesign.rail.withValues(alpha: 0.78),
        border: const Border(bottom: BorderSide(color: KinaiyaDesign.stroke)),
      ),
      child: Row(
        children: [
          ExcludeSemantics(
            child: Container(
              width: 40,
              height: 40,
              decoration: BoxDecoration(
                color: KinaiyaDesign.panel,
                borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
                border: Border.all(color: KinaiyaDesign.stroke),
              ),
              padding: const EdgeInsets.all(4),
              child: Image.asset(
                _mascotAsset,
                fit: BoxFit.contain,
                errorBuilder: (_, _, _) => const Icon(
                  Icons.auto_awesome,
                  color: KinaiyaDesign.cyan,
                  size: 22,
                ),
              ),
            ),
          ),
          const SizedBox(width: 12),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              mainAxisSize: MainAxisSize.min,
              children: [
                Text(
                  'Kinaiya',
                  style: roles.sectionTitle.copyWith(
                    color: KinaiyaDesign.text,
                    fontFamily: KinaiyaDesign.fontFamily,
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  subtitle,
                  style: roles.supportingText.copyWith(
                    color: KinaiyaDesign.cyan,
                    fontFamily: KinaiyaDesign.fontFamily,
                  ),
                ),
              ],
            ),
          ),
          if (ctrl.phase == OnboardingPhase.onboarding)
            OutlinedButton.icon(
              key: const ValueKey('onboarding-skip'),
              onPressed: ctrl.busy ? null : ctrl.dismissForNow,
              style: OutlinedButton.styleFrom(
                foregroundColor: KinaiyaDesign.text,
                backgroundColor: KinaiyaDesign.raised.withValues(alpha: 0.65),
                side: const BorderSide(color: KinaiyaDesign.stroke),
                shape: const StadiumBorder(),
                padding: const EdgeInsets.symmetric(
                  horizontal: 14,
                  vertical: 8,
                ),
              ),
              icon: const Icon(Icons.close, size: 16),
              label: const Text('Skip'),
            ),
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: Listenable.merge([widget.controller, widget.presentation]),
      builder: (context, _) {
        final ctrl = widget.controller;
        final motionOff =
            widget.presentation.preferences.reducedMotion ||
            MediaQuery.of(context).disableAnimations;
        final switchDuration = motionOff
            ? Duration.zero
            : const Duration(milliseconds: 220);

        return Material(
          key: const ValueKey('desktop-onboarding-overlay'),
          color: KinaiyaDesign.background,
          child: Stack(
            fit: StackFit.expand,
            children: [
              ExcludeSemantics(
                child: Image.asset(
                  KinaiyaDesign.moonlitDesktop.asset,
                  fit: BoxFit.cover,
                  errorBuilder: (_, _, _) => const SizedBox.shrink(),
                ),
              ),
              DecoratedBox(
                decoration: BoxDecoration(
                  gradient: LinearGradient(
                    begin: Alignment.topCenter,
                    end: Alignment.bottomCenter,
                    colors: [
                      KinaiyaDesign.background.withValues(alpha: 0.62),
                      KinaiyaDesign.background.withValues(alpha: 0.84),
                    ],
                  ),
                ),
              ),
              SafeArea(
                child: LayoutBuilder(
                  builder: (context, constraints) {
                    final wide = constraints.maxWidth >= 920;
                    final card = Container(
                      decoration: BoxDecoration(
                        color: _glassCardBg,
                        borderRadius: BorderRadius.circular(
                          KinaiyaDesign.radius,
                        ),
                        border: Border.all(color: KinaiyaDesign.stroke),
                        boxShadow: [
                          BoxShadow(
                            color: Colors.black.withValues(alpha: 0.5),
                            blurRadius: 34,
                            offset: const Offset(0, 14),
                          ),
                        ],
                      ),
                      clipBehavior: Clip.antiAlias,
                      child: Column(
                        mainAxisSize: MainAxisSize.min,
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          _buildGlassHeader(context, ctrl),
                          Padding(
                            padding: const EdgeInsets.all(24),
                            child: AnimatedSwitcher(
                              duration: switchDuration,
                              switchInCurve: Curves.easeOutCubic,
                              switchOutCurve: Curves.easeInCubic,
                              child: KeyedSubtree(
                                key: ValueKey(
                                  'onboarding-phase-${ctrl.phase.name}',
                                ),
                                child: switch (ctrl.phase) {
                                  OnboardingPhase.checking => _buildChecking(
                                    context,
                                  ),
                                  OnboardingPhase.needsSetup =>
                                    _buildNeedsSetup(context, ctrl),
                                  OnboardingPhase.hostError => _buildHostError(
                                    context,
                                    ctrl,
                                  ),
                                  OnboardingPhase.onboarding => _buildStepper(
                                    context,
                                    ctrl,
                                    switchDuration,
                                  ),
                                  OnboardingPhase.ready =>
                                    const SizedBox.shrink(),
                                },
                              ),
                            ),
                          ),
                        ],
                      ),
                    );

                    return Center(
                      child: SingleChildScrollView(
                        padding: const EdgeInsets.all(24),
                        child: ConstrainedBox(
                          constraints: BoxConstraints(
                            maxWidth: wide ? 1040 : 760,
                          ),
                          child: wide
                              ? Row(
                                  crossAxisAlignment: CrossAxisAlignment.start,
                                  children: [
                                    SizedBox(
                                      width: 300,
                                      child: _buildCompanionShowcase(
                                        context,
                                        ctrl,
                                        motionOff,
                                        compact: false,
                                      ),
                                    ),
                                    const SizedBox(width: 20),
                                    Expanded(child: card),
                                  ],
                                )
                              : Column(
                                  mainAxisSize: MainAxisSize.min,
                                  crossAxisAlignment:
                                      CrossAxisAlignment.stretch,
                                  children: [
                                    _buildCompanionShowcase(
                                      context,
                                      ctrl,
                                      motionOff,
                                      compact: true,
                                    ),
                                    const SizedBox(height: 16),
                                    card,
                                  ],
                                ),
                        ),
                      ),
                    );
                  },
                ),
              ),
            ],
          ),
        );
      },
    );
  }

  Widget _buildChecking(BuildContext context) {
    final roles = KinaiyaDesign.textRoles(context);
    return Column(
      key: const ValueKey('onboarding-checking'),
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('Starting Kinaiya', style: roles.pageTitle),
        const SizedBox(height: 8),
        Text(
          'Checking local installation, starting configured host services, '
          'and pairing this desktop client…',
          style: roles.supportingText,
        ),
        const SizedBox(height: 20),
        const LinearProgressIndicator(
          color: KinaiyaDesign.cyan,
          backgroundColor: KinaiyaDesign.raised,
        ),
      ],
    );
  }

  Widget _buildNeedsSetup(BuildContext context, OnboardingController ctrl) {
    final roles = KinaiyaDesign.textRoles(context);
    return Column(
      key: const ValueKey('onboarding-needs-setup'),
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('Welcome to Kinaiya', style: roles.pageTitle),
        const SizedBox(height: 8),
        Text(
          'No configured local Kinaiya host was found on this account yet. '
          'Run the Setup Wizard to configure your workspace and providers, '
          'or connect to a remote host.',
          style: roles.supportingText,
        ),
        const SizedBox(height: 16),
        _semanticBadge(
          context,
          variant: SemanticStateVariant.needsAttention,
          text: 'Local host setup needed before starting services.',
        ),
        if (ctrl.errorMessage != null) ...[
          const SizedBox(height: 12),
          Text(
            ctrl.errorMessage!,
            style: TextStyle(color: Theme.of(context).colorScheme.error),
          ),
        ],
        const SizedBox(height: 24),
        Wrap(
          spacing: 12,
          runSpacing: 12,
          children: [
            FilledButton.icon(
              key: const ValueKey('onboarding-run-setup-wizard'),
              onPressed: () => unawaited(ctrl.launchSetupWizard()),
              icon: const Icon(Icons.auto_fix_high_outlined),
              label: const Text('Run Setup Wizard'),
            ),
            OutlinedButton.icon(
              key: const ValueKey('onboarding-recheck'),
              onPressed: () => unawaited(ctrl.retry()),
              icon: const Icon(Icons.refresh),
              label: const Text('Re-check installation'),
            ),
            TextButton(
              key: const ValueKey('onboarding-connect-remote'),
              onPressed: () {
                ctrl.useRemoteHost();
                widget.onRemoteConnect();
              },
              child: const Text('Connect to a Remote Host'),
            ),
          ],
        ),
      ],
    );
  }

  Widget _buildHostError(BuildContext context, OnboardingController ctrl) {
    final roles = KinaiyaDesign.textRoles(context);
    return Column(
      key: const ValueKey('onboarding-host-error'),
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text('Local host could not start', style: roles.pageTitle),
        const SizedBox(height: 12),
        _semanticBadge(
          context,
          variant: SemanticStateVariant.failedOrBlocked,
          text:
              ctrl.errorMessage ??
              'Unable to connect to the local Kinaiya host.',
        ),
        const SizedBox(height: 24),
        Wrap(
          spacing: 12,
          runSpacing: 12,
          children: [
            FilledButton.icon(
              key: const ValueKey('onboarding-retry'),
              onPressed: () => unawaited(ctrl.retry()),
              icon: const Icon(Icons.refresh),
              label: const Text('Retry'),
            ),
            OutlinedButton.icon(
              key: const ValueKey('onboarding-run-setup-wizard'),
              onPressed: () => unawaited(ctrl.launchSetupWizard()),
              icon: const Icon(Icons.auto_fix_high_outlined),
              label: const Text('Run Setup Wizard'),
            ),
            TextButton(
              key: const ValueKey('onboarding-connect-remote'),
              onPressed: () {
                ctrl.useRemoteHost();
                widget.onRemoteConnect();
              },
              child: const Text('Connect to a Remote Host'),
            ),
          ],
        ),
      ],
    );
  }

  Widget _buildStepper(
    BuildContext context,
    OnboardingController ctrl,
    Duration switchDuration,
  ) {
    final roles = KinaiyaDesign.textRoles(context);
    const titles = <String>[
      'Host, Roles & Workspace',
      'Voice Pipeline & Providers',
      'Character, Motion & Audio',
      'Phone Companion & Ready',
    ];
    return Column(
      mainAxisSize: MainAxisSize.min,
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Text(titles[ctrl.step], style: roles.pageTitle),
        const SizedBox(height: 12),
        Wrap(
          spacing: 8,
          runSpacing: 8,
          children: [
            for (var i = 0; i < titles.length; i++)
              ChoiceChip(
                label: Text('${i + 1}. ${titles[i]}'),
                selected: ctrl.step == i,
                selectedColor: KinaiyaDesign.blue.withValues(alpha: 0.28),
                backgroundColor: KinaiyaDesign.raised.withValues(alpha: 0.72),
                side: BorderSide(
                  color: ctrl.step == i
                      ? KinaiyaDesign.cyan
                      : KinaiyaDesign.stroke,
                ),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
                ),
                onSelected: ctrl.busy ? null : (_) => ctrl.goToStep(i),
              ),
          ],
        ),
        const SizedBox(height: 20),
        AnimatedSwitcher(
          duration: switchDuration,
          switchInCurve: Curves.easeOutCubic,
          switchOutCurve: Curves.easeInCubic,
          child: switch (ctrl.step) {
            0 => _buildCardHostWorkspace(context, ctrl),
            1 => _buildCardProviders(context, ctrl),
            2 => _buildCardCharacterAudio(context),
            _ => _buildCardReady(context, ctrl),
          },
        ),
        if (ctrl.errorMessage != null) ...[
          const SizedBox(height: 12),
          Text(
            ctrl.errorMessage!,
            style: TextStyle(color: Theme.of(context).colorScheme.error),
          ),
        ],
        const SizedBox(height: 24),
        SizedBox(
          width: double.infinity,
          child: Wrap(
            alignment: WrapAlignment.spaceBetween,
            crossAxisAlignment: WrapCrossAlignment.center,
            spacing: 12,
            runSpacing: 8,
            children: [
              if (ctrl.step > 0)
                OutlinedButton(
                  key: const ValueKey('onboarding-back'),
                  onPressed: ctrl.busy ? null : ctrl.previousStep,
                  child: const Text('Back'),
                )
              else
                const SizedBox.shrink(),
              if (ctrl.step < 3)
                FilledButton(
                  key: const ValueKey('onboarding-next'),
                  onPressed: ctrl.busy ? null : ctrl.nextStep,
                  child: const Text('Next'),
                )
              else
                FilledButton.icon(
                  key: const ValueKey('onboarding-finish'),
                  onPressed: ctrl.busy
                      ? null
                      : () => unawaited(ctrl.completeOnboarding()),
                  icon: const Icon(Icons.check_circle_outline),
                  label: const Text('Finish & Open Kinaiya'),
                ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildRoleRow(
    BuildContext context, {
    required String role,
    required String summary,
    required bool enabled,
    required int port,
  }) {
    final roles = KinaiyaDesign.textRoles(context);
    final statusColor = enabled ? KinaiyaDesign.green : KinaiyaDesign.muted;
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: Row(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Icon(
            enabled ? Icons.check_circle_outline : Icons.pause_circle_outline,
            size: 18,
            color: statusColor,
          ),
          const SizedBox(width: 8),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  '$role · ${enabled ? 'Enabled (port $port)' : 'Disabled'}',
                  style: roles.primaryContent,
                ),
                Text(summary, style: roles.supportingText),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildCardHostWorkspace(
    BuildContext context,
    OnboardingController ctrl,
  ) {
    final insp = ctrl.installation;
    final topo = insp?.topology;
    final ports = insp?.ports;
    final hostStart = ctrl.hostStart;
    final pair = ctrl.pairResult;
    final roles = KinaiyaDesign.textRoles(context);

    final hostModeText = hostStart == null
        ? (ctrl.state.connected ? 'Connected' : 'Not started')
        : hostStart.externalOwner
        ? 'Attached to already-running local host'
        : 'Started by desktop app';

    final pairText = ctrl.state.sessionAuthenticated
        ? (pair != null ? 'Paired (${pair.deviceId})' : 'Signed in locally')
        : (pair?.paired == true ? 'Paired (${pair!.deviceId})' : 'Not paired');

    final pairedOk = ctrl.state.sessionAuthenticated || pair?.paired == true;

    return Column(
      key: const ValueKey('onboarding-step-0'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _moonlitSurface(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('Host roles & topology', style: roles.sectionTitle),
              const SizedBox(height: 10),
              _buildRoleRow(
                context,
                role: 'Session',
                summary: 'Auth, pairing, and signed desktop/mobile sessions.',
                enabled: true,
                port: ports?.session ?? 8760,
              ),
              _buildRoleRow(
                context,
                role: 'Agent',
                summary: 'Independent task execution inside your workspace.',
                enabled: topo?.agent ?? true,
                port: ports?.agent ?? 8761,
              ),
              _buildRoleRow(
                context,
                role: 'Converse',
                summary: 'Character personality, dialogue, and voice session.',
                enabled: topo?.converse ?? false,
                port: ports?.converse ?? 8762,
              ),
              _buildRoleRow(
                context,
                role: 'Decisions',
                summary: 'Context routing across services without privilege.',
                enabled: topo?.decisions ?? false,
                port: ports?.decisions ?? 8763,
              ),
            ],
          ),
        ),
        const SizedBox(height: 12),
        _moonlitSurface(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('Local connection & workspace', style: roles.sectionTitle),
              const SizedBox(height: 8),
              _semanticBadge(
                context,
                variant: pairedOk
                    ? SemanticStateVariant.completed
                    : SemanticStateVariant.pending,
                text: '$hostModeText · $pairText',
              ),
              const SizedBox(height: 10),
              SelectableText(
                'Authorized workspace: '
                '${insp?.workspace ?? 'Not configured'}',
                style: roles.technicalMetadata,
              ),
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildVoicePipelineOption(
    BuildContext context, {
    required Key key,
    required VoicePipelineChoice choice,
    required VoicePipelineChoice selected,
    required String title,
    required String subtitle,
    required ValueChanged<VoicePipelineChoice> onSelect,
  }) {
    final roles = KinaiyaDesign.textRoles(context);
    final isSelected = choice == selected;
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: InkWell(
        key: key,
        borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
        onTap: () => onSelect(choice),
        child: Container(
          padding: const EdgeInsets.all(12),
          decoration: BoxDecoration(
            color: isSelected
                ? KinaiyaDesign.blue.withValues(alpha: 0.22)
                : KinaiyaDesign.panel.withValues(alpha: 0.65),
            borderRadius: BorderRadius.circular(KinaiyaDesign.radius),
            border: Border.all(
              color: isSelected ? KinaiyaDesign.cyan : KinaiyaDesign.stroke,
            ),
          ),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Icon(
                isSelected
                    ? Icons.radio_button_checked
                    : Icons.radio_button_unchecked,
                size: 18,
                color: isSelected ? KinaiyaDesign.cyan : KinaiyaDesign.muted,
              ),
              const SizedBox(width: 10),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(title, style: roles.primaryContent),
                    const SizedBox(height: 2),
                    Text(subtitle, style: roles.supportingText),
                  ],
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildProviderCard(
    BuildContext context,
    MapEntry<String, HostProviderSummary> entry,
  ) {
    final roles = KinaiyaDesign.textRoles(context);
    final disclosure = entry.value.allowCloud
        ? 'Cloud disclosure'
        : 'Local only';
    return Padding(
      padding: const EdgeInsets.only(bottom: 10),
      child: _moonlitSurface(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              '${entry.key.toUpperCase()} (${entry.value.kind})',
              style: roles.sectionTitle,
            ),
            const SizedBox(height: 4),
            Text('Model: ${entry.value.model}', style: roles.primaryContent),
            Text(
              'Endpoint: ${entry.value.baseUrl} · $disclosure',
              style: roles.supportingText,
            ),
            if (entry.value.credentialEnv != null)
              Text(
                'Credential reference: ${entry.value.credentialEnv}',
                style: roles.technicalMetadata,
              ),
          ],
        ),
      ),
    );
  }

  Widget _buildCardProviders(BuildContext context, OnboardingController ctrl) {
    final providers =
        ctrl.installation?.providers ?? const <String, HostProviderSummary>{};
    final converseEnabled = ctrl.installation?.topology.converse ?? false;
    final roles = KinaiyaDesign.textRoles(context);
    final badgeText = ctrl.readinessChecked
        ? (ctrl.readinessNote ?? 'Metadata checked')
        : 'Configured (not tested)';
    final badgeVariant = ctrl.readinessChecked
        ? SemanticStateVariant.completed
        : SemanticStateVariant.unavailableOrUnknown;

    return Column(
      key: const ValueKey('onboarding-step-1'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _moonlitSurface(
          key: const ValueKey('onboarding-voice-pipeline'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('Voice pipeline mode', style: roles.sectionTitle),
              const SizedBox(height: 4),
              Text(
                converseEnabled
                    ? 'Choose how Converse handles live speech sessions.'
                    : 'Converse is currently disabled in topology; voice '
                          'sessions stay inactive until enabled in Setup.',
                style: roles.supportingText,
              ),
              const SizedBox(height: 12),
              _buildVoicePipelineOption(
                context,
                key: const ValueKey('onboarding-pipeline-cascade'),
                choice: VoicePipelineChoice.cascade,
                selected: ctrl.voicePipeline,
                title: 'Cascade / Modular',
                subtitle:
                    'Separate speech recognition, model response, and voice '
                    'synthesis.',
                onSelect: ctrl.selectVoicePipeline,
              ),
              _buildVoicePipelineOption(
                context,
                key: const ValueKey('onboarding-pipeline-duplex'),
                choice: VoicePipelineChoice.duplexExperimental,
                selected: ctrl.voicePipeline,
                title: 'Duplex / Native Audio (Experimental)',
                subtitle:
                    'Full-duplex native audio transport when supported by '
                    'your provider.',
                onSelect: ctrl.selectVoicePipeline,
              ),
              _buildVoicePipelineOption(
                context,
                key: const ValueKey('onboarding-pipeline-text'),
                choice: VoicePipelineChoice.textOnly,
                selected: ctrl.voicePipeline,
                title: 'Text-only',
                subtitle:
                    'Keep dialogue and Agent runs in text without audio '
                    'streaming.',
                onSelect: ctrl.selectVoicePipeline,
              ),
            ],
          ),
        ),
        const SizedBox(height: 12),
        _semanticBadge(
          context,
          key: const ValueKey('onboarding-readiness-badge'),
          variant: badgeVariant,
          text: badgeText,
        ),
        const SizedBox(height: 14),
        if (providers.isEmpty)
          _moonlitSurface(
            child: Text(
              'No model providers are configured yet. '
              'Open Models or Providers to configure one.',
              style: roles.supportingText,
            ),
          )
        else
          for (final entry in providers.entries)
            _buildProviderCard(context, entry),
        const SizedBox(height: 8),
        Wrap(
          spacing: 8,
          runSpacing: 8,
          children: [
            OutlinedButton.icon(
              key: const ValueKey('onboarding-check-readiness'),
              onPressed: ctrl.busy
                  ? null
                  : () => unawaited(ctrl.checkReadiness()),
              icon: const Icon(Icons.health_and_safety_outlined),
              label: const Text('Check host & model readiness'),
            ),
            TextButton(
              key: const ValueKey('onboarding-open-models'),
              onPressed: () {
                ctrl.dismissForNow();
                widget.onOpenOptions(OptionsPage.models);
              },
              child: const Text('Open Models'),
            ),
            TextButton(
              key: const ValueKey('onboarding-open-providers'),
              onPressed: () {
                ctrl.dismissForNow();
                widget.onOpenOptions(OptionsPage.providers);
              },
              child: const Text('Open Providers'),
            ),
          ],
        ),
      ],
    );
  }

  Widget _buildCardCharacterAudio(BuildContext context) {
    final prefs = widget.presentation.preferences;
    final roles = KinaiyaDesign.textRoles(context);
    final selectedInputs = _inputs.where((d) => d.selected).toList();
    final selectedOutputs = _outputs.where((d) => d.selected).toList();
    final selectedInputId = selectedInputs.length == 1
        ? selectedInputs.single.opaqueId
        : null;
    final selectedOutputId = selectedOutputs.length == 1
        ? selectedOutputs.single.opaqueId
        : null;

    return Column(
      key: const ValueKey('onboarding-step-2'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _moonlitSurface(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('Character & motion', style: roles.sectionTitle),
              SwitchListTile(
                key: const ValueKey('onboarding-reduced-motion'),
                contentPadding: EdgeInsets.zero,
                title: const Text('Reduce motion'),
                subtitle: const Text(
                  'Keep character animation and interface transitions still.',
                ),
                value: prefs.reducedMotion,
                onChanged: (value) => unawaited(
                  widget.presentation.setPreferences(
                    prefs.copyWith(reducedMotion: value),
                  ),
                ),
              ),
              SwitchListTile(
                key: const ValueKey('onboarding-show-converse'),
                contentPadding: EdgeInsets.zero,
                title: const Text('Show Converse view'),
                subtitle: const Text(
                  'Keep the close-up character view in navigation.',
                ),
                value: prefs.showConverseView,
                onChanged: (value) => unawaited(
                  widget.presentation.setPreferences(
                    prefs.copyWith(showConverseView: value),
                  ),
                ),
              ),
              SwitchListTile(
                key: const ValueKey('onboarding-show-captions'),
                contentPadding: EdgeInsets.zero,
                title: const Text('Show captions'),
                subtitle: const Text(
                  'Display spoken conversation text on screen.',
                ),
                value: prefs.showCaptions,
                onChanged: (value) => unawaited(
                  widget.presentation.setPreferences(
                    prefs.copyWith(showCaptions: value),
                  ),
                ),
              ),
            ],
          ),
        ),
        const SizedBox(height: 12),
        _moonlitSurface(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text('Windows audio devices (WASAPI)', style: roles.sectionTitle),
              const SizedBox(height: 4),
              Text(
                'Select your microphone and speaker for this session. '
                'The microphone stays off until you explicitly run a check '
                'or start a call.',
                style: roles.supportingText,
              ),
              const SizedBox(height: 12),
              if (_inputs.isNotEmpty) ...[
                InputDecorator(
                  key: const ValueKey('onboarding-audio-input'),
                  decoration: const InputDecoration(labelText: 'Audio input'),
                  child: DropdownButtonHideUnderline(
                    child: DropdownButton<String>(
                      value: selectedInputId,
                      hint: const Text('Choose an audio input'),
                      isExpanded: true,
                      items: [
                        for (final d in _inputs)
                          DropdownMenuItem(
                            value: d.opaqueId,
                            child: Text(
                              d.label,
                              overflow: TextOverflow.ellipsis,
                            ),
                          ),
                      ],
                      onChanged: _audioBusy
                          ? null
                          : (id) {
                              if (id != null) unawaited(_selectInput(id));
                            },
                    ),
                  ),
                ),
                const SizedBox(height: 12),
              ],
              if (_outputs.isNotEmpty) ...[
                InputDecorator(
                  key: const ValueKey('onboarding-audio-output'),
                  decoration: const InputDecoration(labelText: 'Audio output'),
                  child: DropdownButtonHideUnderline(
                    child: DropdownButton<String>(
                      value: selectedOutputId,
                      hint: const Text('Choose an audio output'),
                      isExpanded: true,
                      items: [
                        for (final d in _outputs)
                          DropdownMenuItem(
                            value: d.opaqueId,
                            child: Text(
                              d.label,
                              overflow: TextOverflow.ellipsis,
                            ),
                          ),
                      ],
                      onChanged: _audioBusy
                          ? null
                          : (id) {
                              if (id != null) unawaited(_selectOutput(id));
                            },
                    ),
                  ),
                ),
                const SizedBox(height: 12),
              ],
              Wrap(
                spacing: 8,
                runSpacing: 8,
                children: [
                  OutlinedButton.icon(
                    key: const ValueKey('onboarding-refresh-audio'),
                    onPressed: _audioBusy
                        ? null
                        : () => unawaited(_refreshAudioDevices()),
                    icon: const Icon(Icons.refresh),
                    label: const Text('Refresh audio devices'),
                  ),
                  OutlinedButton.icon(
                    key: const ValueKey('onboarding-mic-test'),
                    onPressed: widget.audio == null || _micTesting
                        ? null
                        : () => unawaited(_testMicrophone()),
                    icon: const Icon(Icons.mic_none),
                    label: Text(
                      _micTesting ? 'Checking mic…' : 'Test microphone',
                    ),
                  ),
                ],
              ),
              if (_audioNotice != null) ...[
                const SizedBox(height: 8),
                Semantics(
                  liveRegion: true,
                  child: Text(_audioNotice!, style: roles.supportingText),
                ),
              ],
            ],
          ),
        ),
      ],
    );
  }

  Widget _buildCardReady(BuildContext context, OnboardingController ctrl) {
    final roles = KinaiyaDesign.textRoles(context);
    final insp = ctrl.installation;
    final code = ctrl.phonePairingCode;
    final pipelineLabel = switch (ctrl.voicePipeline) {
      VoicePipelineChoice.cascade => 'Cascade / Modular',
      VoicePipelineChoice.duplexExperimental =>
        'Duplex / Native Audio (Experimental)',
      VoicePipelineChoice.textOnly => 'Text-only',
    };
    final motionLabel = widget.presentation.preferences.reducedMotion
        ? 'On'
        : 'Off';

    return Column(
      key: const ValueKey('onboarding-step-3'),
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _moonlitSurface(
          key: const ValueKey('onboarding-phone-companion'),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                children: [
                  const Icon(
                    Icons.smartphone_outlined,
                    size: 20,
                    color: KinaiyaDesign.cyan,
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      'Pair a Phone Companion App? (Android / iOS)',
                      style: roles.sectionTitle,
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 6),
              Text(
                'Generate a short-lived one-time pairing code so your phone '
                'can connect to this local Kinaiya host on your network.',
                style: roles.supportingText,
              ),
              const SizedBox(height: 12),
              Wrap(
                spacing: 8,
                runSpacing: 8,
                crossAxisAlignment: WrapCrossAlignment.center,
                children: [
                  OutlinedButton.icon(
                    key: const ValueKey('onboarding-generate-pairing-code'),
                    onPressed: ctrl.issuingPairingCode || ctrl.busy
                        ? null
                        : () {
                            setState(() => _phoneStepSkipped = false);
                            unawaited(ctrl.issuePhonePairingCode());
                          },
                    icon: const Icon(Icons.qr_code_2_outlined),
                    label: Text(
                      ctrl.issuingPairingCode
                          ? 'Generating code…'
                          : 'Generate Pairing Code',
                    ),
                  ),
                  TextButton(
                    key: const ValueKey('onboarding-skip-phone-pairing'),
                    onPressed: ctrl.busy
                        ? null
                        : () => setState(() => _phoneStepSkipped = true),
                    child: const Text('Skip for now (pair anytime in Options)'),
                  ),
                ],
              ),
              if (ctrl.pairingCodeError != null) ...[
                const SizedBox(height: 10),
                _semanticBadge(
                  context,
                  variant: SemanticStateVariant.failedOrBlocked,
                  text: ctrl.pairingCodeError!,
                ),
              ],
              if (!_phoneStepSkipped && code != null) ...[
                const SizedBox(height: 12),
                _moonlitSurface(
                  color: KinaiyaDesign.panel,
                  borderColor: KinaiyaDesign.cyan,
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        'One-time pairing code',
                        style: roles.supportingText,
                      ),
                      const SizedBox(height: 4),
                      SelectableText(
                        code.pairingCode,
                        key: const ValueKey('onboarding-pairing-code-value'),
                        style: roles.pageTitle.copyWith(
                          color: KinaiyaDesign.cyan,
                          letterSpacing: 3,
                        ),
                      ),
                      const SizedBox(height: 6),
                      SelectableText(
                        'Host URL: ${code.sessionUrl}',
                        style: roles.technicalMetadata,
                      ),
                      const SizedBox(height: 4),
                      Text(
                        'On your phone, open Kinaiya → Connect to Host, '
                        'enter this host URL and pairing code before it '
                        'expires.',
                        style: roles.supportingText,
                      ),
                    ],
                  ),
                ),
              ] else if (_phoneStepSkipped) ...[
                const SizedBox(height: 10),
                _semanticBadge(
                  context,
                  variant: SemanticStateVariant.pending,
                  text: 'Phone pairing skipped — pair anytime in Options.',
                ),
              ],
            ],
          ),
        ),
        const SizedBox(height: 12),
        _moonlitSurface(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              _semanticBadge(
                context,
                variant: SemanticStateVariant.completed,
                text: 'Your desktop workspace is ready.',
              ),
              const SizedBox(height: 12),
              Text(
                'Topology: ${insp?.topology.mode ?? 'agent'} · '
                'Voice: $pipelineLabel · '
                'Reduced motion: $motionLabel',
                style: roles.primaryContent,
              ),
              const SizedBox(height: 8),
              Text(
                'You can revisit this onboarding guide anytime from '
                'Options → Quick setup shortcuts.',
                style: roles.supportingText,
              ),
            ],
          ),
        ),
      ],
    );
  }
}

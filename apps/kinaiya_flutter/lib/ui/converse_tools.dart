import 'dart:async';

import 'package:flutter/material.dart';

import '../api/client.dart';
import 'design_tokens.dart';

/// Owner switch for experimental tool calls during Converse replies.
class ConverseToolsSwitch extends StatefulWidget {
  const ConverseToolsSwitch({
    super.key,
    required this.client,
    required this.active,
  });

  final KinaiyaClient? client;
  final bool Function() active;

  @override
  State<ConverseToolsSwitch> createState() => _ConverseToolsSwitchState();
}

class _ConverseToolsSwitchState extends State<ConverseToolsSwitch> {
  ConverseToolSettings? _settings;
  String? _notice;
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    unawaited(_run((client) => client.converseTools()));
  }

  /// Only a confirmed host answer moves the switch.
  Future<void> _run(
    Future<ConverseToolSettings> Function(KinaiyaClient) request, {
    bool saving = false,
  }) async {
    final client = widget.client;
    if (client == null || _busy || !widget.active()) return;
    setState(() {
      _busy = true;
      _notice = null;
    });
    ConverseToolSettings? settings;
    String? notice;
    try {
      settings = await request(client).timeout(const Duration(seconds: 10));
    } on ApiException catch (error) {
      notice = switch (error.status) {
        404 => 'Update the Converse host to use tool calls.',
        409 => 'This setting changed on another device. Refresh to see it.',
        _ => 'Tool calls are unavailable on this Converse host.',
      };
    } catch (_) {
      notice = saving
          ? 'The change was not confirmed. Refresh to check it.'
          : 'Tool calls could not be checked. Check the Converse connection.';
    }
    if (!mounted || !widget.active()) return;
    setState(() {
      _busy = false;
      _settings = settings;
      _notice = notice;
    });
  }

  @override
  Widget build(BuildContext context) {
    final settings = _settings;
    final note =
        _notice ??
        (settings != null && !settings.modelSupported
            ? 'The selected Converse model connection cannot use tools yet.'
            : null);
    return DesignPanel(
      key: const ValueKey('converse-tools'),
      padding: const EdgeInsets.all(KinaiyaDesign.spaceMd),
      child: Material(
        type: MaterialType.transparency,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            SwitchListTile.adaptive(
              key: const ValueKey('converse-tools-switch'),
              contentPadding: EdgeInsets.zero,
              title: const Text('Converse tool calls (experimental)'),
              subtitle: const Text(
                'Let the Converse model check the time and search this conversation while it replies. Files, web and other work stay with Agent.',
              ),
              value: settings?.enabled ?? false,
              onChanged: settings == null || _busy
                  ? null
                  : (value) => unawaited(
                      _run(
                        (client) =>
                            client.setConverseTools(value, settings.revision),
                        saving: true,
                      ),
                    ),
            ),
            if (note != null)
              Semantics(
                liveRegion: true,
                child: Text(note, key: const ValueKey('converse-tools-notice')),
              ),
            if (_notice != null)
              Align(
                alignment: AlignmentDirectional.centerStart,
                child: TextButton(
                  key: const ValueKey('converse-tools-refresh'),
                  onPressed: _busy
                      ? null
                      : () =>
                            unawaited(_run((client) => client.converseTools())),
                  child: const Text('Refresh'),
                ),
              ),
          ],
        ),
      ),
    );
  }
}

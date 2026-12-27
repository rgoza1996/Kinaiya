import 'package:flutter/material.dart';

import '../config/connection.dart';
import '../config/device_pairing.dart';
import '../state/app_state.dart';

/// Pair-this-device card for apps that cannot use the local launch handoff.
class PairDeviceCard extends StatelessWidget {
  const PairDeviceCard({
    super.key,
    required this.state,
    required this.code,
    required this.onPair,
    required this.onRetry,
  });

  final AppState state;
  final TextEditingController code;
  final VoidCallback onPair, onRetry;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final scheme = theme.colorScheme;
    final busy = state.localSignInState == LocalHostSignInState.connecting;
    final signedIn = state.sessionAuthenticated;
    final saved = state.devicePairing?.saved != null;
    final message = state.deviceNotice ?? state.localSignInError;
    final muted = theme.textTheme.bodySmall?.copyWith(
      color: scheme.onSurfaceVariant,
    );
    return Container(
      key: const Key('pair-device-card'),
      width: double.infinity,
      margin: const EdgeInsets.only(bottom: 12),
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: scheme.surfaceContainerLow,
        borderRadius: BorderRadius.circular(12),
        border: Border.all(color: scheme.outlineVariant),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            busy
                ? 'Signing in…'
                : signedIn && saved
                ? 'This device stays signed in'
                : signedIn
                ? 'Signed in until the app closes'
                : 'Pair this device',
            key: const Key('pair-device-status'),
            style: theme.textTheme.titleSmall?.copyWith(
              fontWeight: FontWeight.w600,
            ),
          ),
          if (!signedIn) ...[
            const SizedBox(height: 6),
            Text(message ?? pairingHelp, style: muted),
            const SizedBox(height: 12),
            TextField(
              key: const Key('pair-device-code'),
              controller: code,
              decoration: const InputDecoration(
                labelText: 'Pairing code',
                hintText: 'ABCD-2345',
              ),
              textCapitalization: TextCapitalization.characters,
              autocorrect: false,
              enableSuggestions: false,
              onSubmitted: busy ? null : (_) => onPair(),
            ),
          ] else if (state.deviceNotice != null) ...[
            const SizedBox(height: 6),
            Text(state.deviceNotice!, style: muted),
          ],
          const SizedBox(height: 8),
          Wrap(
            spacing: 8,
            runSpacing: 4,
            children: [
              if (!signedIn)
                FilledButton.tonal(
                  key: const Key('pair-device-submit'),
                  onPressed: busy ? null : onPair,
                  child: const Text('Pair device'),
                ),
              if (!signedIn && saved)
                OutlinedButton(
                  key: const Key('pair-device-retry'),
                  onPressed: busy ? null : onRetry,
                  child: const Text('Try again'),
                ),
              if (signedIn) ManageDevicesButton(state: state),
              if (saved)
                TextButton(
                  key: const Key('pair-device-forget'),
                  onPressed: busy ? null : state.forgetDevice,
                  child: const Text('Sign out this device'),
                ),
            ],
          ),
        ],
      ),
    );
  }
}

class ManageDevicesButton extends StatelessWidget {
  const ManageDevicesButton({super.key, required this.state});
  final AppState state;

  @override
  Widget build(BuildContext context) => OutlinedButton.icon(
    key: const Key('manage-devices'),
    onPressed: () {
      final owner = state.connection, pairing = state.devicePairing;
      if (owner == null || pairing == null) return;
      showDialog<void>(
        context: context,
        builder: (_) => OwnerDevicesDialog(pairing: pairing, owner: owner),
      );
    },
    icon: const Icon(Icons.phonelink_setup, size: 18),
    label: const Text('Pair or manage devices'),
  );
}

/// Issues a code for another device and lists every device that can sign in.
/// Bound to the connection it was opened for.
class OwnerDevicesDialog extends StatefulWidget {
  const OwnerDevicesDialog({
    super.key,
    required this.pairing,
    required this.owner,
  });
  final DevicePairing pairing;
  final ConnectionProfile owner;

  @override
  State<OwnerDevicesDialog> createState() => _OwnerDevicesDialogState();
}

class _OwnerDevicesDialogState extends State<OwnerDevicesDialog> {
  List<OwnerDevice>? _devices;
  ({String code, DateTime expiresAt})? _code;
  String? _error;
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    _run(() async => _devices = await widget.pairing.devices(widget.owner));
  }

  Future<void> _run(Future<void> Function() action) async {
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await action();
    } on LocalSignInException catch (error) {
      _error = error.message;
    } catch (_) {
      _error = 'The host sent an unexpected response.';
    }
    if (mounted) setState(() => _busy = false);
  }

  String _day(DateTime value) =>
      MaterialLocalizations.of(context).formatMediumDate(value);

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final code = _code, devices = _devices;
    return AlertDialog(
      title: const Text('Paired devices'),
      content: ConstrainedBox(
        constraints: const BoxConstraints(maxWidth: 420),
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              if (code != null) ...[
                SelectableText(
                  code.code,
                  key: const Key('issued-pairing-code'),
                  style: theme.textTheme.headlineMedium?.copyWith(
                    fontWeight: FontWeight.w700,
                    letterSpacing: 3,
                  ),
                ),
                const SizedBox(height: 4),
                Text(
                  'Enter this code on the new device under Options → Connection. '
                  'It works once and expires at '
                  '${TimeOfDay.fromDateTime(code.expiresAt).format(context)}. '
                  'The new device gets full owner access.',
                ),
                const SizedBox(height: 12),
              ],
              if (_error != null)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: Text(
                    _error!,
                    style: TextStyle(color: theme.colorScheme.error),
                  ),
                ),
              if (devices == null && _busy) const LinearProgressIndicator(),
              if (devices != null && devices.isEmpty)
                const Text('No devices are paired yet.'),
              for (final device in devices ?? const <OwnerDevice>[])
                ListTile(
                  contentPadding: EdgeInsets.zero,
                  title: Text(device.label),
                  subtitle: Text(
                    device.id == widget.owner.deviceId
                        ? 'This device'
                        : 'Paired ${_day(device.createdAt)} · last used '
                              '${_day(device.lastUsedAt ?? device.createdAt)}',
                  ),
                  trailing: device.id == widget.owner.deviceId
                      ? null
                      : TextButton(
                          key: Key('revoke-${device.id}'),
                          onPressed: _busy
                              ? null
                              : () => _run(
                                  () async => _devices = await widget.pairing
                                      .revoke(widget.owner, device.id),
                                ),
                          child: const Text('Revoke'),
                        ),
                ),
            ],
          ),
        ),
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: const Text('Close'),
        ),
        FilledButton(
          key: const Key('issue-pairing-code'),
          onPressed: _busy
              ? null
              : () => _run(
                  () async =>
                      _code = await widget.pairing.issueCode(widget.owner),
                ),
          child: Text(code == null ? 'Pair another device' : 'New code'),
        ),
      ],
    );
  }
}

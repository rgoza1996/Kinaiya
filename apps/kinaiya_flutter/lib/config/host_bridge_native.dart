import 'dart:io';

import 'package:flutter/services.dart';

import 'host_bridge.dart';

const _hostBridgeChannelName = 'dev.kinaiya/host_bridge_v1';

class NativeHostBridge implements HostBridge {
  const NativeHostBridge({
    MethodChannel channel = const MethodChannel(_hostBridgeChannelName),
  }) : _channel = channel;

  final MethodChannel _channel;

  Future<Map<Object?, Object?>> _invokeMap(
    String method, [
    Map<String, Object?>? args,
  ]) async {
    try {
      final raw = await _channel.invokeMethod<Object?>(method, args);
      if (raw is! Map) {
        throw HostBridgeException(
          'invalid_response',
          'Unexpected response from $method.',
        );
      }
      return raw;
    } on PlatformException catch (error) {
      throw HostBridgeException(error.code, error.message ?? error.code);
    } on MissingPluginException {
      throw const HostBridgeException(
        'bridge_unavailable',
        'Desktop host bridge is unavailable on this platform.',
      );
    }
  }

  @override
  Future<HostInstallation> inspectInstallation() async =>
      HostInstallation.fromMap(await _invokeMap('inspectInstallation'));

  @override
  Future<HostRuntimeStatus> localHostStatus() async =>
      HostRuntimeStatus.fromMap(await _invokeMap('localHostStatus'));

  @override
  Future<HostStartResult> startLocalHost({int timeoutMs = 15000}) async =>
      HostStartResult.fromMap(
        await _invokeMap('startLocalHost', <String, Object?>{
          'timeout_ms': timeoutMs,
        }),
      );

  @override
  Future<bool> stopLocalHost() async {
    final map = await _invokeMap('stopLocalHost');
    return map['stopped'] == true;
  }

  @override
  Future<HostPairResult> pairLocalDesktop() async =>
      HostPairResult.fromMap(await _invokeMap('pairLocalDesktop'));

  @override
  Future<HostPairingCode> issueOwnerPairingCode() async =>
      HostPairingCode.fromMap(await _invokeMap('issueOwnerPairingCode'));

  @override
  Future<bool> completeOnboarding(bool completed) async {
    final map = await _invokeMap('completeOnboarding', <String, Object?>{
      'completed': completed,
    });
    return map['completed'] == true;
  }

  @override
  Future<bool> launchSetupWizard({
    String mode = 'wizard',
    String? section,
  }) async {
    final args = <String, Object?>{'mode': mode};
    if (section != null && section.isNotEmpty) {
      args['section'] = section;
    }
    final map = await _invokeMap('launchSetupWizard', args);
    return map['launched'] == true;
  }
}

HostBridge? createDesktopHostBridge() =>
    Platform.isWindows ? const NativeHostBridge() : null;

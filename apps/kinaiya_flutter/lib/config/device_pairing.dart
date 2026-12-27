/// Signs this device in to a Kinaiya host with a one-time code, then keeps it
/// signed in with its own revocable credential (#763).
///
/// The host owner token is never stored. The device credential goes only into
/// platform-protected storage and only to the Session address it was issued by.
library;

import 'dart:async';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:http/http.dart' as http;

import 'connection.dart';
import 'credential_picker.dart';
import 'service_root.dart';
import 'transport_problem.dart';

const deviceNotPaired = 'DeviceNotPaired';
const pairingHelp =
    'Enter a pairing code to sign in. To get one, open Options → Connection on '
    'a device that is already signed in, or run kinaiya pair on the host.';

/// The host this device is paired with, and the credential it was issued.
class SavedDevice {
  const SavedDevice({
    required this.sessionUrl,
    required this.agentUrl,
    required this.converseUrl,
    this.decisionsUrl,
    required this.credential,
  });

  final String sessionUrl, agentUrl, converseUrl;
  final String? decisionsUrl;
  final String credential;

  static final _credential = RegExp(r'^kny_refr_[A-Za-z0-9_-]{32,128}$');

  /// Null when the stored value is damaged or no longer meets the URL rules.
  static SavedDevice? decode(String? raw) {
    if (raw == null) return null;
    try {
      final json = jsonDecode(raw);
      if (json is! Map || json['version'] != 1) return null;
      final saved = SavedDevice(
        sessionUrl: json['session_url'] as String,
        agentUrl: json['agent_url'] as String,
        converseUrl: json['converse_url'] as String,
        decisionsUrl: json['decisions_url'] as String?,
        credential: json['credential'] as String,
      );
      return _credential.hasMatch(saved.credential) &&
              saved.profile.validateUrls() == null
          ? saved
          : null;
    } catch (_) {
      return null;
    }
  }

  String encode() => jsonEncode({
    'version': 1,
    'session_url': sessionUrl,
    'agent_url': agentUrl,
    'converse_url': converseUrl,
    'decisions_url': decisionsUrl,
    'credential': credential,
  });

  /// Addresses only; carries no authority.
  ConnectionProfile get profile => ConnectionProfile(
    sessionUrl: sessionUrl,
    agentUrl: agentUrl,
    converseUrl: converseUrl,
    decisionsUrl: decisionsUrl,
    ownerToken: '',
  );
}

abstract interface class DeviceStore {
  Future<SavedDevice?> read();

  /// Throws when the device cannot keep the credential safely.
  Future<void> write(SavedDevice device);
  Future<void> clear();
}

/// Android Keystore or iOS Keychain, through this app's own native channel.
class NativeDeviceStore implements DeviceStore {
  const NativeDeviceStore();
  static const _channel = MethodChannel('dev.kinaiya/device_credential_v1');

  @override
  Future<SavedDevice?> read() async =>
      SavedDevice.decode(await _channel.invokeMethod<String>('read'));

  @override
  Future<void> write(SavedDevice device) =>
      _channel.invokeMethod<void>('write', device.encode());

  @override
  Future<void> clear() => _channel.invokeMethod<void>('clear');
}

/// The loopback page's IndexedDB pairing. It keeps only the credential, so only
/// a host on the standard local ports can be remembered.
class BrowserDeviceStore implements DeviceStore {
  const BrowserDeviceStore();

  @override
  Future<SavedDevice?> read() async {
    final proof = await readDeviceProof();
    return proof == null
        ? null
        : SavedDevice(
            sessionUrl: defaultSessionUrl,
            agentUrl: defaultAgentUrl,
            converseUrl: defaultConverseUrl,
            decisionsUrl: defaultDecisionsUrl,
            credential: proof,
          );
  }

  @override
  Future<void> write(SavedDevice device) async {
    if (device.sessionUrl != defaultSessionUrl ||
        device.agentUrl != defaultAgentUrl ||
        device.converseUrl != defaultConverseUrl) {
      throw UnsupportedError('Only the standard local host is remembered');
    }
    await rememberDeviceProof(device.credential);
  }

  @override
  Future<void> clear() => forgetDeviceProof();
}

/// One signed-in device as listed by the host.
class OwnerDevice {
  OwnerDevice.fromJson(Map<String, Object?> json)
    : id = json['device_id'] as String,
      name = json['device_name'] as String,
      createdAt = _time(json['created_at'] as int),
      lastUsedAt = json['last_used_at'] == null
          ? null
          : _time(json['last_used_at'] as int);

  final String id, name;
  final DateTime createdAt;
  final DateTime? lastUsedAt;

  static DateTime _time(int seconds) =>
      DateTime.fromMillisecondsSinceEpoch(seconds * 1000);

  /// Browser pairings are created by the local web host with fixed labels.
  String get label => switch (name) {
    'web_browser' || 'recovery' || 'rotation' => 'Web browser',
    _ => name,
  };
}

class DevicePairing {
  DevicePairing(
    this._store, {
    this.acceptsCode = true,
    http.Client? httpClient,
    this.deviceName,
  }) : _httpClient = httpClient;

  final DeviceStore _store;
  final http.Client? _httpClient;

  /// False in the web app, which pairs through its own local launch handoff.
  final bool acceptsCode;
  final String? deviceName;

  /// Last value read from or written to storage.
  SavedDevice? saved;

  Future<SavedDevice?> _load() async {
    try {
      return saved = await _store.read();
    } catch (_) {
      return saved = null; // Unreadable storage only means pairing again.
    }
  }

  /// Exchanges the saved credential for a fresh session.
  Future<LocalSignInResult> signIn() async {
    final device = await _load();
    if (device == null) {
      throw const LocalSignInException(pairingHelp, code: deviceNotPaired);
    }
    final Map<String, Object?> json;
    try {
      json = await _post(device.sessionUrl, '/v1/owner/devices/renew', {
        'refresh_token': device.credential,
      });
    } on LocalSignInException catch (error) {
      if (!error.proofRejected) rethrow;
      // Keep the addresses on screen; the credential is useless now.
      throw const LocalSignInException(
        'This device is no longer paired with the host. $pairingHelp',
        code: deviceNotPaired,
      );
    }
    return _session(json, device.profile);
  }

  /// Redeems a one-time code at the Session address in [target].
  Future<LocalSignInResult> pair(String code, ConnectionProfile target) async {
    final json = await _post(target.sessionUrl, '/v1/owner/pairings/redeem', {
      'code': code.trim(),
      'device_name': deviceName ?? _platformName,
    });
    final session = _session(json, target);
    final device = SavedDevice(
      sessionUrl: target.sessionUrl,
      agentUrl: target.agentUrl,
      converseUrl: target.converseUrl,
      decisionsUrl: target.decisionsUrl,
      credential: json['refresh_token'] as String,
    );
    try {
      await _store.write(device);
    } catch (_) {
      // Do not leave a device on the host that nothing can use or renew.
      try {
        await revoke(target.withToken(session.ownerToken), session.deviceId!);
      } catch (_) {
        /* It expires on the host. */
      }
      throw const LocalSignInException(
        'This device could not store its credential securely, so it was not paired.',
      );
    }
    saved = device;
    return session;
  }

  /// Pairs this device using an owner token that [verified] already proved.
  Future<void> remember(ConnectionProfile verified) async {
    final issued = await issueCode(verified);
    await pair(issued.code, verified);
  }

  Future<void> forget() async {
    await _store.clear();
    saved = null;
  }

  /// Requires an authenticated owner connection.
  Future<({String code, DateTime expiresAt})> issueCode(
    ConnectionProfile owner,
  ) async {
    final json = await _post(
      owner.sessionUrl,
      '/v1/owner/pairings',
      const {},
      token: owner.ownerToken,
    );
    return (
      code: json['pairing_code'] as String,
      expiresAt: OwnerDevice._time(json['expires_at'] as int),
    );
  }

  Future<List<OwnerDevice>> devices(ConnectionProfile owner) async => _devices(
    await _request(
      'GET',
      owner.sessionUrl,
      '/v1/owner/devices',
      token: owner.ownerToken,
    ),
  );

  Future<List<OwnerDevice>> revoke(ConnectionProfile owner, String id) async =>
      _devices(
        await _post(
          owner.sessionUrl,
          '/v1/owner/devices/$id/revoke',
          const {},
          token: owner.ownerToken,
        ),
      );

  static List<OwnerDevice> _devices(Map<String, Object?> json) => [
    for (final item in json['devices'] as List)
      OwnerDevice.fromJson((item as Map).cast<String, Object?>()),
  ];

  static LocalSignInResult _session(
    Map<String, Object?> json,
    ConnectionProfile target,
  ) => LocalSignInResult(
    ownerToken: json['session_token'] as String,
    deviceId: json['device_id'] as String,
    sessionUrl: target.sessionUrl,
    agentUrl: target.agentUrl,
    converseUrl: target.converseUrl,
    decisionsUrl: target.decisionsUrl,
    loopbackOnly: false,
  );

  static String get _platformName => kIsWeb
      ? 'Web browser'
      : switch (defaultTargetPlatform) {
          TargetPlatform.android => 'Android device',
          TargetPlatform.iOS => 'iPhone or iPad',
          TargetPlatform.windows => 'Windows desktop',
          _ => 'Desktop app',
        };

  Future<Map<String, Object?>> _post(
    String root,
    String path,
    Map<String, Object?> body, {
    String? token,
  }) => _request('POST', root, path, body: body, token: token);

  Future<Map<String, Object?>> _request(
    String method,
    String root,
    String path, {
    Map<String, Object?>? body,
    String? token,
  }) async {
    final client = _httpClient ?? http.Client();
    try {
      // A redirect must never carry a code or credential to another address.
      final request = http.Request(
        method,
        Uri.parse('${normalizeServiceRoot(root)}$path'),
      )..followRedirects = false;
      if (token != null) request.headers['Authorization'] = 'Bearer $token';
      if (body != null) {
        request.headers['Content-Type'] = 'application/json';
        request.body = jsonEncode(body);
      }
      final http.Response response;
      try {
        response = await client
            .send(request)
            .then(http.Response.fromStream)
            .timeout(const Duration(seconds: 10));
      } catch (error) {
        throw LocalSignInException(
          transportProblemMessage(classifyTransportError(error)),
        );
      }
      Object? decoded;
      try {
        decoded = jsonDecode(response.body);
      } on FormatException {
        // Something other than a Kinaiya host answered.
      }
      final json = decoded is Map ? decoded.cast<String, Object?>() : null;
      if (response.statusCode == 200 && json != null) return json;
      if (response.statusCode == 404 || response.statusCode == 405) {
        throw const LocalSignInException(
          'This address does not support device pairing. Check the Session service URL, or update the Kinaiya host.',
        );
      }
      final detail = json?['detail'];
      throw LocalSignInException(
        detail is String
            ? detail
            : 'The host refused the request (${response.statusCode}).',
        code: json?['code'] as String?,
        statusCode: response.statusCode,
      );
    } finally {
      if (_httpClient == null) client.close();
    }
  }
}

/// Web sign-in: the local launch host first, then the Session service for a
/// remembered browser when no launch host serves this page (development).
Future<LocalSignInResult> signInFromBrowser(
  DevicePairing pairing, {
  LocalSignInExchange launch = exchangeLocalSignIn,
}) async {
  try {
    return await launch();
  } catch (error) {
    // A coded refusal is the launch host's answer. Anything else is not one.
    if (error is LocalSignInException && error.code != null) rethrow;
    try {
      return await pairing.signIn();
    } on LocalSignInException {
      // Report the original failure below.
    }
    rethrow;
  }
}

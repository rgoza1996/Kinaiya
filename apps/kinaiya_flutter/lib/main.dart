import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';

import 'api/client.dart';
import 'app.dart';
import 'audio/speech_audio.dart';
import 'config/connection.dart';
import 'config/device_pairing.dart';
import 'config/host_bridge.dart';
import 'state/app_state.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  final localPage = kIsWeb && isLocalBrokerPage(Uri.base);
  final pairing = !kIsWeb
      ? DevicePairing(const NativeDeviceStore())
      : localPage
      ? DevicePairing(const BrowserDeviceStore(), acceptsCode: false)
      : null;
  final hostBridge = createDesktopHostBridge();
  final state = AppState(
    devicePairing: pairing,
    localSignInExchange: pairing == null
        ? null
        : localPage
        ? () => signInFromBrowser(pairing)
        : pairing.signIn,
  );
  // Real HTTP transport. Tests inject a labeled mock via connect(injected:).
  state.clientFactory = (ConnectionProfile profile) => KinaiyaClient(
    sessionBase: profile.sessionUrl,
    agentBase: profile.agentUrl,
    converseBase: profile.converseUrl,
    decisionsBase: profile.decisionsUrl,
    ownerToken: profile.ownerToken,
  );
  runApp(
    KinaiyaApp(
      state: state,
      audio: hostBridge != null ? speechAudio() : null,
      hostBridge: hostBridge,
    ),
  );
}

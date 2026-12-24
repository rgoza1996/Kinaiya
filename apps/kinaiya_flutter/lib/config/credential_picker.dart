import 'credential_picker_stub.dart'
    if (dart.library.js_interop) 'credential_picker_web.dart'
    as platform;

Future<String?> chooseCredential() => platform.chooseCredential();

Future<void> exportCredential(String filename, String content) =>
    platform.exportCredential(filename, content);

Future<String?> readDeviceProof() => platform.readDeviceProof();

Future<void> rememberDeviceProof(String proof) =>
    platform.rememberDeviceProof(proof);

Future<void> forgetDeviceProof() => platform.forgetDeviceProof();

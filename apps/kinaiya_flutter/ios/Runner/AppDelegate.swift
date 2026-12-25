import Flutter
import Security
import UIKit

@main
@objc class AppDelegate: FlutterAppDelegate, FlutterImplicitEngineDelegate {
  override func application(
    _ application: UIApplication,
    didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?
  ) -> Bool {
    return super.application(application, didFinishLaunchingWithOptions: launchOptions)
  }

  func didInitializeImplicitFlutterEngine(_ engineBridge: FlutterImplicitEngineBridge) {
    let registry = engineBridge.pluginRegistry
    GeneratedPluginRegistrant.register(with: registry)
    if !registry.hasPlugin(PresentationStoragePlugin.pluginKey),
       let registrar = registry.registrar(forPlugin: PresentationStoragePlugin.pluginKey) {
      PresentationStoragePlugin.register(with: registrar)
    }
    if !registry.hasPlugin(DistributionPlugin.pluginKey),
       let registrar = registry.registrar(forPlugin: DistributionPlugin.pluginKey) {
      DistributionPlugin.register(with: registrar)
    }
    if !registry.hasPlugin(DeviceCredentialPlugin.pluginKey),
       let registrar = registry.registrar(forPlugin: DeviceCredentialPlugin.pluginKey) {
      DeviceCredentialPlugin.register(with: registrar)
    }
  }
}

/// Keeps this device's revocable host credential in the Keychain (#763).
///
/// One item, readable only while this device is unlocked and never synced or
/// restored to another device. Failures never include the value.
final class DeviceCredentialPlugin: NSObject, FlutterPlugin {
  static let pluginKey = "KinaiyaDeviceCredentialPlugin"
  private static let maxBytes = 8192
  private static let item: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: "dev.kinaiya.device-credential-v1",
    kSecAttrAccount as String: "device",
  ]

  static func register(with registrar: FlutterPluginRegistrar) {
    let channel = FlutterMethodChannel(
      name: "dev.kinaiya/device_credential_v1", binaryMessenger: registrar.messenger())
    registrar.addMethodCallDelegate(DeviceCredentialPlugin(), channel: channel)
  }

  func handle(_ call: FlutterMethodCall, result: @escaping FlutterResult) {
    switch call.method {
    case "read":
      var query = Self.item
      query[kSecReturnData as String] = true
      var found: CFTypeRef?
      let status = SecItemCopyMatching(query as CFDictionary, &found)
      if status == errSecItemNotFound {
        result(nil)
      } else if status == errSecSuccess, let data = found as? Data,
                let value = String(data: data, encoding: .utf8) {
        result(value)
      } else {
        result(Self.unavailable)
      }
    case "write":
      guard let value = call.arguments as? String,
            let data = value.data(using: .utf8), data.count <= Self.maxBytes else {
        result(Self.unavailable)
        return
      }
      let content: [String: Any] = [
        kSecValueData as String: data,
        kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
      ]
      var status = SecItemUpdate(Self.item as CFDictionary, content as CFDictionary)
      if status == errSecItemNotFound {
        status = SecItemAdd(
          Self.item.merging(content) { _, new in new } as CFDictionary, nil)
      }
      result(status == errSecSuccess ? nil : Self.unavailable)
    case "clear":
      let status = SecItemDelete(Self.item as CFDictionary)
      result(status == errSecSuccess || status == errSecItemNotFound ? nil : Self.unavailable)
    default:
      result(FlutterMethodNotImplemented)
    }
  }

  private static var unavailable: FlutterError {
    FlutterError(
      code: "credential_unavailable", message: "Secure storage is unavailable.", details: nil)
  }
}

/// Opens an official Kinaiya GitHub release page in the browser (#264).
///
/// The URL is re-validated here, independently of Dart. The app never downloads or
/// installs its own update; the user's sideloading tool installs the IPA.
final class DistributionPlugin: NSObject, FlutterPlugin {
  static let pluginKey = "KinaiyaDistributionPlugin"
  private static let officialReleasePage =
    #"\Ahttps://github\.com/rgoza1996/Kinaiya/releases/tag/(v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)|nightly-[1-9][0-9]{0,18}-[0-9a-f]{12})\z"#

  static func register(with registrar: FlutterPluginRegistrar) {
    let channel = FlutterMethodChannel(
      name: "kinaiya/distribution", binaryMessenger: registrar.messenger())
    let instance = DistributionPlugin()
    registrar.addMethodCallDelegate(instance, channel: channel)
  }

  func handle(_ call: FlutterMethodCall, result: @escaping FlutterResult) {
    guard call.method == "openReleasePage" else {
      result(FlutterMethodNotImplemented)
      return
    }
    guard let raw = call.arguments as? String,
          raw.range(of: Self.officialReleasePage, options: .regularExpression) != nil,
          let url = URL(string: raw) else {
      result(false)
      return
    }
    UIApplication.shared.open(url, options: [:]) { opened in result(opened) }
  }
}

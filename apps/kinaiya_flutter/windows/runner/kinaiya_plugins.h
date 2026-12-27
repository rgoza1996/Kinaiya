#ifndef KINAIYA_PLUGINS_H_
#define KINAIYA_PLUGINS_H_

#include <flutter/plugin_registry.h>

// Registers Kinaiya's native Windows platform plugins on the Flutter engine:
// - KinaiyaWasapiAudioPlugin      (dev.kinaiya/speech_audio_v1)
// - KinaiyaDeviceCredentialPlugin (dev.kinaiya/device_credential_v1)
// - KinaiyaPresentationStoragePlugin (dev.kinaiya/presentation_storage_v1)
// - KinaiyaDistributionPlugin     (kinaiya/distribution)
void RegisterKinaiyaPlugins(flutter::PluginRegistry* registry);

#endif  // KINAIYA_PLUGINS_H_

#ifndef KINAIYA_SETUP_WIZARD_UI_H_
#define KINAIYA_SETUP_WIZARD_UI_H_

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include "setup_preflight.h"

#include <string>

namespace kinaiya::setup {

struct WizardLaunchOptions {
  bool installed_mode = false;
  bool force_wizard = false;
  bool uninstall_ui = false;
  bool shell_integration = true;
  bool desktop_shortcut = false;
  std::string channel = "stable";
  std::string reconfigure_section;
  std::wstring bundle_dir;
  std::wstring explicit_python;
  std::wstring self_exe;
  InstallLayout layout;
};

// Runs the native Win32 GUI Setup & Maintenance Wizard message loop.
// Returns process exit code (0 on success/user cancel).
int RunSetupWizardGui(HINSTANCE hInstance, const WizardLaunchOptions& opts);

}  // namespace kinaiya::setup

#endif  // KINAIYA_SETUP_WIZARD_UI_H_

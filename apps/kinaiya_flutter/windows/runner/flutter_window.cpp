#include "flutter_window.h"

#include <flutter/generated_plugin_registrant.h>

#include <optional>

#include "kinaiya_host_bridge.h"
#include "kinaiya_plugins.h"

namespace kinaiya::desktop {

KinaiyaFlutterWindow::KinaiyaFlutterWindow(const flutter::DartProject& project)
    : project_(project) {}

KinaiyaFlutterWindow::~KinaiyaFlutterWindow() = default;

bool KinaiyaFlutterWindow::OnCreate() {
  RECT bounds = ClientRect();
  const int width = bounds.right - bounds.left;
  const int height = bounds.bottom - bounds.top;

  controller_ =
      std::make_unique<flutter::FlutterViewController>(width, height, project_);
  if (controller_->engine() == nullptr || controller_->view() == nullptr) {
    return false;
  }

  RegisterPlugins(controller_->engine());
  RegisterKinaiyaPlugins(controller_->engine());

  SetChildWindow(controller_->view()->GetNativeWindow());
  controller_->ForceRedraw();
  return true;
}

void KinaiyaFlutterWindow::OnDestroy() {
  kinaiya::win::ShutdownOwnedLocalHosts();
  controller_.reset();
}

LRESULT KinaiyaFlutterWindow::HandleMessage(HWND hwnd,
                                            UINT message,
                                            WPARAM wparam,
                                            LPARAM lparam) {
  if (controller_ != nullptr) {
    std::optional<LRESULT> handled =
        controller_->HandleTopLevelWindowProc(hwnd, message, wparam, lparam);
    if (handled.has_value()) {
      return *handled;
    }
  }

  if (message == WM_FONTCHANGE && controller_ != nullptr) {
    controller_->engine()->ReloadSystemFonts();
  }

  return DesktopWindow::HandleMessage(hwnd, message, wparam, lparam);
}

}  // namespace kinaiya::desktop

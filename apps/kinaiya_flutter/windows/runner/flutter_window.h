#ifndef KINAIYA_RUNNER_FLUTTER_WINDOW_H_
#define KINAIYA_RUNNER_FLUTTER_WINDOW_H_

#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>

#include <memory>

#include "win32_window.h"

namespace kinaiya::desktop {

// Hosts the Flutter desktop view controller and registers Kinaiya's native
// Windows platform plugins.
class KinaiyaFlutterWindow final : public DesktopWindow {
 public:
  explicit KinaiyaFlutterWindow(const flutter::DartProject& project);
  ~KinaiyaFlutterWindow() override;

  KinaiyaFlutterWindow(const KinaiyaFlutterWindow&) = delete;
  KinaiyaFlutterWindow& operator=(const KinaiyaFlutterWindow&) = delete;

 protected:
  bool OnCreate() override;
  void OnDestroy() override;
  LRESULT HandleMessage(HWND hwnd,
                        UINT message,
                        WPARAM wparam,
                        LPARAM lparam) override;

 private:
  flutter::DartProject project_;
  std::unique_ptr<flutter::FlutterViewController> controller_;
};

}  // namespace kinaiya::desktop

#endif  // KINAIYA_RUNNER_FLUTTER_WINDOW_H_

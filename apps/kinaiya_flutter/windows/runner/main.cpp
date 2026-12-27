#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>
#include <objbase.h>

#include <cstdlib>
#include <vector>

#include "flutter_window.h"
#include "utils.h"

namespace {

class ScopedStaApartment {
 public:
  ScopedStaApartment() {
    HRESULT hr = ::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    initialized_ = (hr == S_OK || hr == S_FALSE);
  }
  ~ScopedStaApartment() {
    if (initialized_) {
      ::CoUninitialize();
    }
  }

 private:
  bool initialized_ = false;
};

}  // namespace

int APIENTRY wWinMain(HINSTANCE instance,
                      HINSTANCE prev,
                      wchar_t* command_line,
                      int show_command) {
  (void)instance;
  (void)prev;
  (void)command_line;
  (void)show_command;

  if (!::AttachConsole(ATTACH_PARENT_PROCESS) && ::IsDebuggerPresent()) {
    CreateAndAttachConsole();
  }

  ScopedStaApartment com_apartment;

  flutter::DartProject project(L"data");
  std::vector<std::string> arguments = GetCommandLineArguments();
  project.set_dart_entrypoint_arguments(std::move(arguments));

  kinaiya::desktop::KinaiyaFlutterWindow window(project);
  kinaiya::desktop::WindowGeometry geometry;
  geometry.x = 64;
  geometry.y = 48;
  geometry.width = 1280;
  geometry.height = 800;
  if (!window.Open(L"Kinaiya", geometry)) {
    return EXIT_FAILURE;
  }
  window.RequestQuitOnClose(true);

  MSG msg{};
  while (::GetMessageW(&msg, nullptr, 0, 0)) {
    ::TranslateMessage(&msg);
    ::DispatchMessageW(&msg);
  }

  return EXIT_SUCCESS;
}

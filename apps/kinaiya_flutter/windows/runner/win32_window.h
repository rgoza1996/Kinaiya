#ifndef KINAIYA_RUNNER_WIN32_WINDOW_H_
#define KINAIYA_RUNNER_WIN32_WINDOW_H_

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <cstdint>
#include <functional>
#include <string>

namespace kinaiya::desktop {

struct WindowGeometry {
  int x = 0;
  int y = 0;
  int width = 1280;
  int height = 800;
};

// Lightweight DPI-aware Win32 top-level window host for Kinaiya's desktop shell.
class DesktopWindow {
 public:
  DesktopWindow() = default;
  virtual ~DesktopWindow();

  DesktopWindow(const DesktopWindow&) = delete;
  DesktopWindow& operator=(const DesktopWindow&) = delete;

  bool Open(const std::wstring& title, const WindowGeometry& geometry);
  void Close();

  HWND hwnd() const { return hwnd_; }
  void SetChildWindow(HWND child_hwnd);
  RECT ClientRect() const;
  void RequestQuitOnClose(bool quit) { quit_on_close_ = quit; }

 protected:
  virtual bool OnCreate() = 0;
  virtual void OnDestroy() = 0;
  virtual LRESULT HandleMessage(HWND hwnd,
                                UINT message,
                                WPARAM wparam,
                                LPARAM lparam);

 private:
  static LRESULT CALLBACK WindowProc(HWND hwnd,
                                     UINT message,
                                     WPARAM wparam,
                                     LPARAM lparam);
  static const wchar_t* EnsureClassRegistered();
  static int ScaleLogical(int logical_px, UINT dpi);

  void SyncChildBounds();
  void ApplyDarkTitleBar();

  HWND hwnd_ = nullptr;
  HWND child_hwnd_ = nullptr;
  bool quit_on_close_ = true;
};

}  // namespace kinaiya::desktop

#endif  // KINAIYA_RUNNER_WIN32_WINDOW_H_

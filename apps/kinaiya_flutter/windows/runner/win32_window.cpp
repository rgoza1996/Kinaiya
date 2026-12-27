#include "win32_window.h"

#include <dwmapi.h>

#include "Resource.h"

namespace kinaiya::desktop {

namespace {

constexpr wchar_t kWindowClassName[] = L"KINAIYA_DESKTOP_HOST";

#ifndef DWMWA_USE_IMMERSIVE_DARK_MODE
#define DWMWA_USE_IMMERSIVE_DARK_MODE 20
#endif

}  // namespace

DesktopWindow::~DesktopWindow() { Close(); }

const wchar_t* DesktopWindow::EnsureClassRegistered() {
  static ATOM class_atom = 0;
  if (class_atom != 0) return kWindowClassName;

  HINSTANCE instance = ::GetModuleHandleW(nullptr);
  WNDCLASSEXW wcex{};
  wcex.cbSize = sizeof(WNDCLASSEXW);
  wcex.style = CS_HREDRAW | CS_VREDRAW;
  wcex.lpfnWndProc = &DesktopWindow::WindowProc;
  wcex.hInstance = instance;
  wcex.hIcon = ::LoadIconW(instance, MAKEINTRESOURCEW(IDI_APP_ICON));
  wcex.hCursor = ::LoadCursorW(nullptr, IDC_ARROW);
  wcex.hbrBackground = reinterpret_cast<HBRUSH>(COLOR_WINDOW + 1);
  wcex.lpszClassName = kWindowClassName;
  wcex.hIconSm = wcex.hIcon;

  class_atom = ::RegisterClassExW(&wcex);
  return kWindowClassName;
}

int DesktopWindow::ScaleLogical(int logical_px, UINT dpi) {
  return ::MulDiv(logical_px, static_cast<int>(dpi), USER_DEFAULT_SCREEN_DPI);
}

bool DesktopWindow::Open(const std::wstring& title,
                         const WindowGeometry& geometry) {
  Close();
  const wchar_t* cls = EnsureClassRegistered();

  POINT origin{geometry.x, geometry.y};
  HMONITOR monitor = ::MonitorFromPoint(origin, MONITOR_DEFAULTTOPRIMARY);
  UINT dpi = USER_DEFAULT_SCREEN_DPI;
  if (monitor != nullptr) {
    // Use system DPI if per-monitor helper is unavailable.
    HDC screen_dc = ::GetDC(nullptr);
    if (screen_dc != nullptr) {
      dpi = static_cast<UINT>(::GetDeviceCaps(screen_dc, LOGPIXELSX));
      ::ReleaseDC(nullptr, screen_dc);
    }
  }

  const int scaled_w = ScaleLogical(geometry.width, dpi);
  const int scaled_h = ScaleLogical(geometry.height, dpi);
  const int pos_x = (geometry.x == 0) ? CW_USEDEFAULT : ScaleLogical(geometry.x, dpi);
  const int pos_y = (geometry.y == 0) ? CW_USEDEFAULT : ScaleLogical(geometry.y, dpi);

  HWND created = ::CreateWindowExW(
      0, cls, title.c_str(), WS_OVERLAPPEDWINDOW, pos_x, pos_y, scaled_w,
      scaled_h, nullptr, nullptr, ::GetModuleHandleW(nullptr), this);
  if (created == nullptr) return false;

  // Query exact per-window DPI after creation and resize cleanly.
  UINT win_dpi = ::GetDpiForWindow(created);
  if (win_dpi != 0 && win_dpi != dpi) {
    ::SetWindowPos(created, nullptr, 0, 0, ScaleLogical(geometry.width, win_dpi),
                   ScaleLogical(geometry.height, win_dpi),
                   SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE);
  }

  ApplyDarkTitleBar();
  ::ShowWindow(created, SW_SHOWNORMAL);
  ::UpdateWindow(created);
  return hwnd_ != nullptr;
}

void DesktopWindow::Close() {
  if (hwnd_ != nullptr) {
    ::DestroyWindow(hwnd_);
    hwnd_ = nullptr;
  }
}

void DesktopWindow::SetChildWindow(HWND child_hwnd) {
  child_hwnd_ = child_hwnd;
  if (child_hwnd_ != nullptr && hwnd_ != nullptr) {
    ::SetParent(child_hwnd_, hwnd_);
    SyncChildBounds();
    ::SetFocus(child_hwnd_);
  }
}

RECT DesktopWindow::ClientRect() const {
  RECT rc{};
  if (hwnd_ != nullptr) {
    ::GetClientRect(hwnd_, &rc);
  }
  return rc;
}

void DesktopWindow::SyncChildBounds() {
  if (hwnd_ == nullptr || child_hwnd_ == nullptr) return;
  RECT rc = ClientRect();
  ::MoveWindow(child_hwnd_, rc.left, rc.top, rc.right - rc.left,
               rc.bottom - rc.top, TRUE);
}

void DesktopWindow::ApplyDarkTitleBar() {
  if (hwnd_ == nullptr) return;
  BOOL dark = TRUE;
  ::DwmSetWindowAttribute(hwnd_, DWMWA_USE_IMMERSIVE_DARK_MODE, &dark,
                          sizeof(dark));
}

LRESULT DesktopWindow::HandleMessage(HWND hwnd,
                                     UINT message,
                                     WPARAM wparam,
                                     LPARAM lparam) {
  switch (message) {
    case WM_DESTROY:
      hwnd_ = nullptr;
      OnDestroy();
      if (quit_on_close_) {
        ::PostQuitMessage(0);
      }
      return 0;

    case WM_DPICHANGED: {
      const auto* suggested = reinterpret_cast<const RECT*>(lparam);
      if (suggested != nullptr) {
        ::SetWindowPos(hwnd, nullptr, suggested->left, suggested->top,
                       suggested->right - suggested->left,
                       suggested->bottom - suggested->top,
                       SWP_NOZORDER | SWP_NOACTIVATE);
      }
      return 0;
    }

    case WM_SIZE:
      SyncChildBounds();
      return 0;

    case WM_GETMINMAXINFO: {
      auto* info = reinterpret_cast<MINMAXINFO*>(lparam);
      if (info != nullptr) {
        UINT dpi = ::GetDpiForWindow(hwnd);
        if (dpi == 0) dpi = USER_DEFAULT_SCREEN_DPI;
        info->ptMinTrackSize.x = ScaleLogical(360, dpi);
        info->ptMinTrackSize.y = ScaleLogical(560, dpi);
        return 0;
      }
      break;
    }

    case WM_ACTIVATE:
      if (child_hwnd_ != nullptr) {
        ::SetFocus(child_hwnd_);
      }
      return 0;

    default:
      break;
  }
  return ::DefWindowProcW(hwnd, message, wparam, lparam);
}

LRESULT CALLBACK DesktopWindow::WindowProc(HWND hwnd,
                                           UINT message,
                                           WPARAM wparam,
                                           LPARAM lparam) {
  if (message == WM_NCCREATE) {
    const auto* cs = reinterpret_cast<const CREATESTRUCTW*>(lparam);
    auto* self = reinterpret_cast<DesktopWindow*>(cs->lpCreateParams);
    ::SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
    self->hwnd_ = hwnd;
    return TRUE;
  }

  auto* self = reinterpret_cast<DesktopWindow*>(
      ::GetWindowLongPtrW(hwnd, GWLP_USERDATA));
  if (self != nullptr) {
    if (message == WM_CREATE) {
      return self->OnCreate() ? 0 : -1;
    }
    return self->HandleMessage(hwnd, message, wparam, lparam);
  }
  return ::DefWindowProcW(hwnd, message, wparam, lparam);
}

}  // namespace kinaiya::desktop

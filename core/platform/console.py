"""Cross-platform console/TTY, VT100, masked secret input, and key-reading helpers."""

from __future__ import annotations

import ctypes
import io
import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, TextIO

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _STD_INPUT_HANDLE = -10
    _STD_OUTPUT_HANDLE = -11
    _ENABLE_PROCESSED_OUTPUT = 0x0001
    _ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
    _ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    _kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    _kernel32.GetStdHandle.restype = wintypes.HANDLE
    _kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetConsoleMode.restype = wintypes.BOOL
    _kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.SetConsoleMode.restype = wintypes.BOOL
    _kernel32.FlushConsoleInputBuffer.argtypes = [wintypes.HANDLE]
    _kernel32.FlushConsoleInputBuffer.restype = wintypes.BOOL
    _kernel32.SetConsoleOutputCP.argtypes = [wintypes.UINT]
    _kernel32.SetConsoleOutputCP.restype = wintypes.BOOL
    _kernel32.SetConsoleCP.argtypes = [wintypes.UINT]
    _kernel32.SetConsoleCP.restype = wintypes.BOOL


def enable_vt100(stream: Any = None) -> bool:
    """Enable VT100 ANSI escape processing on Windows consoles; return True if supported."""
    if not IS_WINDOWS:
        target = sys.stdout if stream is None else stream
        try:
            return bool(getattr(target, "isatty", lambda: False)())
        except Exception:
            return False

    handle = None
    if stream is not None and stream is not sys.stdin:
        try:
            fd = stream.fileno()
            if isinstance(fd, int) and fd >= 0:
                cand = msvcrt.get_osfhandle(fd)
                mode = wintypes.DWORD(0)
                if _kernel32.GetConsoleMode(wintypes.HANDLE(cand), ctypes.byref(mode)):
                    handle = wintypes.HANDLE(cand)
        except Exception:
            handle = None
    if handle is None:
        h = _kernel32.GetStdHandle(_STD_OUTPUT_HANDLE)
        if h and h != _INVALID_HANDLE_VALUE:
            handle = h
    if handle is None:
        return False
    mode = wintypes.DWORD(0)
    if not _kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return False
    desired = mode.value | _ENABLE_PROCESSED_OUTPUT | _ENABLE_VIRTUAL_TERMINAL_PROCESSING
    if not _kernel32.SetConsoleMode(handle, desired):
        return False
    return True


def is_tui_supported(stream: Any = None, env: Mapping[str, str] | None = None) -> bool:
    """Check whether interactive terminal UI is enabled and supported."""
    active_env = os.environ if env is None else env
    if active_env.get("KINAIYA_NO_TUI", "").strip().lower() in {"1", "true", "yes"}:
        return False
    term = active_env.get("TERM", "").strip().lower()
    if term in {"dumb", "unknown", "none"}:
        return False
    if not IS_WINDOWS and not term:
        return False
    target = sys.stdin if stream is None else stream
    if not hasattr(target, "isatty"):
        return False
    try:
        if not bool(target.isatty()):
            return False
    except Exception:
        return False
    if IS_WINDOWS:
        return enable_vt100(None if target is sys.stdin else target)
    return True


def flush_console_input(stream: Any = None) -> None:
    """Flush buffered unread terminal input keystrokes."""
    if not IS_WINDOWS:
        try:
            import termios

            target = sys.stdin if stream is None else stream
            if hasattr(target, "fileno"):
                termios.tcflush(target.fileno(), termios.TCIFLUSH)
        except Exception:
            pass
        return

    try:
        h_in = _kernel32.GetStdHandle(_STD_INPUT_HANDLE)
        if h_in and h_in != _INVALID_HANDLE_VALUE:
            _kernel32.FlushConsoleInputBuffer(h_in)
        while msvcrt.kbhit():
            msvcrt.getwch()
    except Exception:
        pass


class _WinConsoleTerminal:
    """Bidirectional UTF-8 console adapter backed by CONIN$/CONOUT$ or stdio fallback."""

    def __init__(self, reader: TextIO, writer: TextIO, *, owns_handles: bool) -> None:
        self._reader = reader
        self._writer = writer
        self._owns_handles = owns_handles

    def readline(self, size: int = -1) -> str:
        return self._reader.readline(size)

    def read(self, size: int = -1) -> str:
        return self._reader.read(size)

    def write(self, text: str) -> int:
        return self._writer.write(text)

    def flush(self) -> None:
        self._writer.flush()

    def isatty(self) -> bool:
        try:
            return bool(self._reader.isatty()) and bool(self._writer.isatty())
        except Exception:
            return False

    def fileno(self) -> int:
        return self._reader.fileno()

    def close(self) -> None:
        if not self._owns_handles:
            return
        try:
            self._writer.close()
        finally:
            self._reader.close()


@contextmanager
def open_console_terminal() -> Iterator[Any]:
    """Open the controlling terminal for line-oriented interactive prompts."""
    if not IS_WINDOWS:
        with open("/dev/tty", "r+b", buffering=0) as raw:
            with io.TextIOWrapper(
                raw, encoding="utf-8", line_buffering=True, write_through=True
            ) as terminal:
                yield terminal
        return

    enable_vt100()
    try:
        _kernel32.SetConsoleCP(65001)
        _kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass

    try:
        con_in_raw = open("CONIN$", "rb", buffering=0)
        con_out_raw = open("CONOUT$", "wb", buffering=0)
    except OSError:
        yield _WinConsoleTerminal(sys.stdin, sys.stdout, owns_handles=False)
        return

    reader = io.TextIOWrapper(con_in_raw, encoding="utf-8", newline="")
    writer = io.TextIOWrapper(
        con_out_raw, encoding="utf-8", line_buffering=True, write_through=True
    )
    term = _WinConsoleTerminal(reader, writer, owns_handles=True)
    try:
        yield term
    finally:
        term.close()


def read_masked_secret(
    tty: Any,
    prompt: str,
    *,
    getpass_fn: Callable[[str], str] | None = None,
) -> str:
    """Read a secret line without echoing characters to the terminal."""
    if getpass_fn is not None:
        tty.write(prompt)
        tty.flush()
        try:
            raw = getpass_fn("")
        except (KeyboardInterrupt, EOFError):
            tty.write("\n")
            tty.flush()
            raise
        tty.write("\n")
        tty.flush()
        return raw

    fileno: int | None = None
    is_tty = False
    if hasattr(tty, "isatty"):
        try:
            is_tty = bool(tty.isatty())
        except Exception:
            is_tty = False
    if is_tty and hasattr(tty, "fileno"):
        try:
            fd = tty.fileno()
            if isinstance(fd, int) and os.isatty(fd):
                fileno = fd
        except (OSError, ValueError, io.UnsupportedOperation):
            fileno = None

    if not IS_WINDOWS and fileno is not None:
        import termios

        tty.write(prompt)
        tty.flush()
        old_attrs = termios.tcgetattr(fileno)
        new_attrs = list(old_attrs)
        new_attrs[3] = new_attrs[3] & ~termios.ECHO
        try:
            termios.tcsetattr(fileno, termios.TCSADRAIN, new_attrs)
            line = tty.readline()
        finally:
            termios.tcsetattr(fileno, termios.TCSADRAIN, old_attrs)
            tty.write("\n")
            tty.flush()
        if not line:
            raise EOFError("Terminal input closed")
        return line.rstrip("\r\n")

    if IS_WINDOWS and fileno is not None:
        tty.write(prompt)
        tty.flush()
        chars: list[str] = []
        try:
            while True:
                ch = msvcrt.getwch()
                if ch in ("\r", "\n"):
                    break
                if ch == "\x03":
                    raise KeyboardInterrupt
                if ch in ("\x04", "\x1a"):
                    if not chars:
                        raise EOFError("Terminal input closed")
                    break
                if ch in ("\x08", "\x7f"):
                    if chars:
                        chars.pop()
                    continue
                if ch in ("\x00", "\xe0"):
                    # Consume second scan code of special key.
                    msvcrt.getwch()
                    continue
                chars.append(ch)
        finally:
            tty.write("\n")
            tty.flush()
        return "".join(chars)

    tty.write(prompt)
    tty.flush()
    line = tty.readline()
    if not line:
        raise EOFError("Terminal input closed")
    return line.rstrip("\r\n")


def read_key_nonblocking(timeout_ms: int = 60) -> str | None:
    """Read a single character/key within timeout_ms, or return None on timeout."""
    if not IS_WINDOWS:
        import select

        try:
            fd = sys.stdin.fileno()
        except Exception:
            return None
        ready, _, _ = select.select([fd], [], [], max(0.0, timeout_ms / 1000.0))
        if not ready:
            return None
        data = os.read(fd, 1)
        return data.decode("latin1") if data else None

    deadline = time.monotonic() + max(0.0, timeout_ms / 1000.0)
    while not msvcrt.kbhit():
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.005)
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        ext = msvcrt.getwch()
        return {
            "H": "UP",
            "P": "DOWN",
            "K": "LEFT",
            "M": "RIGHT",
        }.get(ext, "")
    if ch == "\x03":
        raise KeyboardInterrupt
    return ch

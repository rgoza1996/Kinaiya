"""Unit tests for core.platform.console (lazy imports, VT100, KINAIYA_NO_TUI, masked secrets)."""

from __future__ import annotations

import io
import subprocess
import sys

import pytest

from core.platform.console import (
    enable_vt100,
    flush_console_input,
    is_tui_supported,
    open_console_terminal,
    read_masked_secret,
)

IS_WINDOWS = sys.platform == "win32"


class _MockTTYStream:
    def __init__(self, *, is_tty: bool = True) -> None:
        self._is_tty = is_tty
        self.written: list[str] = []

    def isatty(self) -> bool:
        return self._is_tty

    def write(self, text: str) -> int:
        self.written.append(text)
        return len(text)

    def flush(self) -> None:
        pass


def test_no_top_level_curses_or_termios_import_on_windows() -> None:
    if not IS_WINDOWS:
        pytest.skip("Windows lazy-import check")
    probe = (
        "import sys\n"
        "import core.platform\n"
        "import core.platform.console\n"
        "assert 'curses' not in sys.modules, 'curses imported at top level'\n"
        "assert 'termios' not in sys.modules, 'termios imported at top level'\n"
        "print('OK')\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, f"stdout={res.stdout!r} stderr={res.stderr!r}"
    assert res.stdout.strip() == "OK"


@pytest.mark.parametrize(
    "env",
    [
        {"KINAIYA_NO_TUI": "1"},
        {"KINAIYA_NO_TUI": "true"},
        {"KINAIYA_NO_TUI": "YES"},
        {"TERM": "dumb"},
        {"TERM": "unknown"},
    ],
)
def test_kinaiya_no_tui_and_dumb_term_fallback(env: dict[str, str]) -> None:
    tty = _MockTTYStream(is_tty=True)
    assert is_tui_supported(stream=tty, env=env) is False


def test_non_tty_stream_is_not_tui_supported_and_enable_vt100_graceful() -> None:
    buf = io.StringIO()
    assert is_tui_supported(stream=buf, env={"TERM": "xterm-256color"}) is False
    # Redirected StringIO has no console handle; enable_vt100 returns False without raising.
    assert enable_vt100(buf) is False


def test_is_tui_supported_calls_enable_vt100_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    if not IS_WINDOWS:
        pytest.skip("Windows VT100 dispatch check")
    tty = _MockTTYStream(is_tty=True)
    monkeypatch.setattr("core.platform.console.enable_vt100", lambda stream=None: True)
    assert is_tui_supported(stream=tty, env={}) is True

    monkeypatch.setattr("core.platform.console.enable_vt100", lambda stream=None: False)
    assert is_tui_supported(stream=tty, env={}) is False


def test_read_masked_secret_with_getpass_fn() -> None:
    out = io.StringIO()
    secret = read_masked_secret(
        out,
        "API key: ",
        getpass_fn=lambda _prompt: "sk-secret-value-123",
    )
    assert secret == "sk-secret-value-123"
    assert out.getvalue() == "API key: \n"
    assert "sk-secret-value-123" not in out.getvalue()


def test_read_masked_secret_with_getpass_interrupt_writes_newline() -> None:
    out = io.StringIO()

    def _abort(_prompt: str) -> str:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        read_masked_secret(out, "Token: ", getpass_fn=_abort)
    assert out.getvalue() == "Token: \n"


def test_read_masked_secret_non_tty_stream() -> None:
    class _NonTTY:
        def __init__(self, line: str) -> None:
            self._line = line
            self.output = ""

        def isatty(self) -> bool:
            return False

        def write(self, text: str) -> int:
            self.output += text
            return len(text)

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            val, self._line = self._line, ""
            return val

    tty = _NonTTY("my-token-abc\r\n")
    assert read_masked_secret(tty, "Prompt: ") == "my-token-abc"
    assert tty.output == "Prompt: "

    empty_tty = _NonTTY("")
    with pytest.raises(EOFError):
        read_masked_secret(empty_tty, "Prompt: ")


def test_flush_console_input_and_open_console_terminal_safe() -> None:
    flush_console_input(io.StringIO())
    flush_console_input(None)

    if IS_WINDOWS:
        with open_console_terminal() as term:
            assert hasattr(term, "readline")
            assert hasattr(term, "write")
            assert hasattr(term, "flush")
            assert hasattr(term, "isatty")

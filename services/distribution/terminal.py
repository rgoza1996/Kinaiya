"""Line-oriented controlling-terminal I/O without seek-requiring buffering."""

from contextlib import contextmanager

from core.platform.console import open_console_terminal


@contextmanager
def open_terminal():
    with open_console_terminal() as terminal:
        yield terminal

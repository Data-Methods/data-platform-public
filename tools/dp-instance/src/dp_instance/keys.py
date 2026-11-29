"""One keypress, with the standard library only."""

from __future__ import annotations

import os
import sys


def read_key() -> str:
    """Return one key, lower-cased. Ctrl-C, or the terminal closing, raises KeyboardInterrupt."""
    if sys.platform == "win32":
        import msvcrt

        key = msvcrt.getwch()
    else:
        import termios
        import tty

        descriptor = sys.stdin.fileno()
        saved = termios.tcgetattr(descriptor)
        try:
            # Switch at once: waiting for pending output to drain can stall the key while the
            # terminal is still drawing.
            tty.setcbreak(descriptor, termios.TCSANOW)
            read = os.read(descriptor, 1)
            key = read.decode(errors="ignore") if read else "\x04"
        finally:
            termios.tcsetattr(descriptor, termios.TCSANOW, saved)
    if key in ("\x03", "\x04"):
        raise KeyboardInterrupt
    return key.lower()


def flush() -> None:
    """Drop what was typed before a keypress question showed, so a key pressed early never
    answers it.

    Only keypress questions flush; a prompt for a value keeps what was typed or pasted ahead.
    """
    if sys.platform == "win32":
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
    elif sys.stdin.isatty():
        import termios

        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)


def choose(allowed: str, default: str | None = None) -> str:
    """The first allowed key pressed after the question shows; Enter gives the default, if any."""
    flush()
    while True:
        key = read_key()
        if key in ("\r", "\n") and default is not None:
            return default
        if key and key in allowed:
            return key

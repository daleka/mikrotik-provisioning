import ctypes
from ctypes import wintypes
from functools import cache
import logging
import os
import sys


ACTION_COLOR = 93
STAGE_COLOR = 96
SUCCESS_COLOR = 92
ERROR_COLOR = 91
_CONTROL_CODES = {code: f"\\x{code:02x}" for code in (27, *range(128, 160))}


@cache
def _supports_color(stream):
    if stream is None or not stream.isatty():
        return False
    if sys.platform != "win32":
        return os.environ.get("TERM") != "dumb"
    try:
        from msvcrt import get_osfhandle

        handle = wintypes.HANDLE(get_osfhandle(stream.fileno()))
        kernel = ctypes.windll.kernel32
        mode = wintypes.DWORD()
        if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        vt_mode = mode.value | 0x0005
        return vt_mode == mode.value or bool(kernel.SetConsoleMode(handle, vt_mode))
    except (ImportError, OSError, ValueError):
        return False


def _colorize(message, color, enabled):
    if not enabled:
        return message
    message = message.translate(_CONTROL_CODES)
    return f"\x1b[{color}m{message}\x1b[0m" if color is not None else message


def print_action(message, *, end="\n"):
    print(_colorize(message, ACTION_COLOR, _supports_color(sys.stdout)), end=end, flush=True)


class ConsoleFormatter(logging.Formatter):
    def __init__(self, stream):
        super().__init__("%(message)s")
        self.color_enabled = _supports_color(stream)

    def format(self, record):
        color = getattr(record, "console_color", None)
        if record.levelno >= logging.ERROR:
            color = ERROR_COLOR
        elif record.levelno >= logging.WARNING:
            color = ACTION_COLOR
        return _colorize(super().format(record), color, self.color_enabled)

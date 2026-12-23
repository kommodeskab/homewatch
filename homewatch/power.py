"""System keep-awake helper (uses Win32 SetThreadExecutionState on Windows)."""

from __future__ import annotations

import ctypes
import sys

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


class KeepAwake:
    """Prevent Windows from idling to sleep while a camera stream is active."""

    def __init__(self) -> None:
        self._active = False

    def enable(self) -> bool:
        if self._active:
            return True
        if sys.platform != "win32":
            self._active = True
            return False
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
            self._active = True
            return True
        except Exception:
            return False

    def disable(self) -> None:
        if not self._active:
            return
        self._active = False
        if sys.platform == "win32":
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
            except Exception:
                pass

    def __enter__(self) -> KeepAwake:
        self.enable()
        return self

    def __exit__(self, *_args: object) -> None:
        self.disable()

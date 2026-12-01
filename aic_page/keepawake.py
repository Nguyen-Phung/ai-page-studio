"""Keep Windows from going back to sleep while the unattended run is working.

The daily task wakes the laptop at 08:00, but a woken machine is free to fall asleep again as soon as it looks
idle - and a run that is waiting on the network or on Gemini does not look busy to Windows. Half a cycle done
and the machine asleep again is worse than a clean miss, because it leaves a week half drafted. While the run
is in progress it tells Windows the system is required, and it lets go afterwards so the machine can sleep.
"""
import ctypes
import sys
from contextlib import contextmanager

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set(flags: int) -> int:
    """SetThreadExecutionState, or nothing at all where it does not exist."""
    if sys.platform != "win32":
        return 0
    return ctypes.windll.kernel32.SetThreadExecutionState(flags)


@contextmanager
def keep_awake():
    """Hold the system awake for the length of the block, and always give it back - even on an exception."""
    try:
        _set(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except OSError:
        pass                      # failing to ask is not a reason to fail the run
    try:
        yield
    finally:
        try:
            _set(ES_CONTINUOUS)
        except OSError:
            pass

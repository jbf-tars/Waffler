"""A computer whose disk is slow to swap a file in, as Windows CI's is.

    PYTHONPATH=tests python -m pytest tests -p _slow_disk

A pytest plugin (not a test): every os.replace off the main thread waits a
little first. It shows up code that says something is done before it is saved,
and tests that look before the save has landed. On 22 Dec 2026 it gave, on a
Mac in four minutes, failures the Windows and Mac checks had found one at a time."""
import os
import threading
import time

WAIT_S = 0.06
_replace = os.replace


def _slow(src, dst, **kw):
    if threading.current_thread() is not threading.main_thread():
        time.sleep(WAIT_S)
    return _replace(src, dst, **kw)


os.replace = _slow

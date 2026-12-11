"""Waffler's voice model, fetched the first time the person turns on
"Recognise people by voice" (Settings), never before.

The model is not in the app (the owner's choice, 10 Dec 2026). This fetches
the one file voices.py pins: voices.MODEL_URL (a fixed commit of the
WeSpeaker repository on Hugging Face), checked against voices.MODEL_BYTES
and voices.MODEL_SHA256 before it is used, into the app's models folder
(<data folder>/models/voice/, beside nothing else), with its licence notice
beside it (CC BY 4.0). It arrives as a part-file and takes its name in one
rename, so a half-written file is never used; anything that is not exactly
the pinned file is thrown away. About 27 MB (SIZE_MB, said on screen).

When it runs: when the setting is turned on (meetings_bridge, PUT
/settings), and when Waffler starts with the setting on and no model here
(meetings_ctl: the last try did not finish). Turning the setting off stops a
download in progress and removes what arrived. Nothing else is sent: one GET
of the pinned address. A failure is kept as one plain sentence for Settings
and tried again only on the next turn-on or start.

`_http_get` is the one network call; tests replace it (tests/conftest.py
refuses the real one in every test).
"""
from __future__ import annotations

import hashlib
import os
import shutil
import threading
from pathlib import Path

from . import voices

SIZE_MB = round(voices.MODEL_BYTES / 1_000_000)          # 26,530,309 bytes: "27 MB"
CHUNK = 256 * 1024
SPACE_MARGIN = 50 * 1024 * 1024                          # free space kept besides the file itself
TIMEOUT_S = (15, 60)                                     # connect, and each read

NOT_HERE, DOWNLOADING, READY, FAILED = "not_downloaded", "downloading", "ready", "failed"
OFFLINE = "The voice model couldn't be downloaded. Check you're online, then turn this off and on again."
DAMAGED = "The voice model didn't download properly, so Waffler threw it away. Turn this off and on to try again."
NO_SPACE = f"There isn't enough free disk space for the voice model ({SIZE_MB} MB)."

NOTICE = f"""\
WeSpeaker ResNet34-LM speaker model (voxceleb_resnet34_LM.onnx)
Fetched into Waffler's data folder (models/voice/) only after the user turns
on "Recognise people by voice"; used by src/meetings/voices.py to tell
speakers apart and recognise people the user has named. Not modified.
Made by the WeSpeaker project (https://github.com/wenet-e2e/wespeaker),
trained on the VoxCeleb datasets; source:
https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM
(commit {voices.MODEL_REVISION}, {voices.MODEL_BYTES} bytes, SHA-256 {voices.MODEL_SHA256}).
Licence: Creative Commons Attribution 4.0 International (CC BY 4.0),
https://creativecommons.org/licenses/by/4.0/ . Waffler's own code that runs
it (src/meetings/onnx_lite.py, voices.py) is Waffler's, not WeSpeaker's."""

_lock = threading.Lock()
_cancel = threading.Event()
_thread: threading.Thread | None = None
_state = {"state": NOT_HERE, "done": 0, "error": ""}


class _Stopped(Exception):
    pass


class _Failed(Exception):
    """The download failed: the sentence to show is the argument."""


def _http_get(url: str):
    """One streamed GET of the pinned address: an object with `status_code`,
    `url` (where the answer came from, after redirects), `iter_content(n)`
    and `close()`. Replaced in tests."""
    import requests
    return requests.get(url, stream=True, timeout=TIMEOUT_S)


def _free_bytes(folder: Path) -> int | None:
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


def notice_path() -> Path:
    path = voices.model_path()
    return path.with_name(path.stem + ".NOTICE.txt")


def present() -> bool:
    """The model file is here at its pinned size (its SHA-256 is checked
    each time it is loaded: voices.load_model)."""
    try:
        path = voices.model_path()
        return path.is_file() and path.stat().st_size == voices.MODEL_BYTES
    except OSError:
        return False


def status() -> dict:
    """For Settings: {"state": not_downloaded | downloading | ready | failed,
    "percent", "bytes_done", "bytes_total", "size_mb", "error"}. Cheap: it
    reads one file's size."""
    total = voices.MODEL_BYTES
    with _lock:
        state, done, error = _state["state"], _state["done"], _state["error"]
    if state != DOWNLOADING:
        if present():
            state, done, error = READY, total, ""
        elif state == READY:
            state, done = NOT_HERE, 0
        else:
            done = 0
    return {"state": state, "percent": int(done * 100 / total) if total else 0, "bytes_done": done,
            "bytes_total": total, "size_mb": SIZE_MB, "error": error if state == FAILED else ""}


def start(done=None) -> dict:
    """Fetch the model in the background unless it is here or on its way.
    `done(status)` is called when the download ends. Returns status() at once."""
    global _thread
    if present():
        return status()
    stopping = None
    with _lock:
        if _state["state"] == DOWNLOADING:
            if not _cancel.is_set():
                return status()
            stopping = _thread             # turned off a moment ago and on again: that one stops first
    if stopping is not None:
        stopping.join(10)
    with _lock:
        if _state["state"] == DOWNLOADING:
            return status()
        _state.update(state=DOWNLOADING, done=0, error="")
        _cancel.clear()

        def run():
            _run()
            if done is not None:
                try:
                    done(status())
                except Exception:  # noqa: BLE001 - the caller's trouble is not the download's
                    pass
        _thread = threading.Thread(target=run, daemon=True, name="voice-model-download")
        _thread.start()
    return status()


def cancel() -> bool:
    """Stop a download in progress (the setting was turned off); what arrived
    is removed. True when one was running."""
    with _lock:
        if _state["state"] != DOWNLOADING:
            return False
        _cancel.set()
        return True


def wait(timeout: float = 30.0) -> None:
    """Until no download runs (tests, and quitting)."""
    t = _thread
    if t is not None:
        t.join(timeout)


def reset() -> None:
    """Forget the last failure (tests)."""
    with _lock:
        if _state["state"] != DOWNLOADING:
            _state.update(state=NOT_HERE, done=0, error="")


def _run() -> None:
    """The download, on its own thread. Never raises."""
    state, error = FAILED, OFFLINE
    try:
        _download()
        state, error = READY, ""
    except _Stopped:
        state, error = NOT_HERE, ""
    except _Failed as e:
        error = str(e)
    except OSError as e:
        error = NO_SPACE if getattr(e, "errno", None) == 28 else OFFLINE
    except Exception:  # noqa: BLE001 - never let a download take a thread down
        error = OFFLINE
    with _lock:
        _state.update(state=state, error=error, done=voices.MODEL_BYTES if state == READY else 0)
    if state == READY:
        voices.model_embedder(refresh=True)          # loaded (and checked again) for the next meeting


def _download() -> None:
    final = voices.model_path()
    folder = final.parent
    folder.mkdir(parents=True, exist_ok=True)
    free = _free_bytes(folder)
    if free is not None and free < voices.MODEL_BYTES + SPACE_MARGIN:
        raise _Failed(NO_SPACE)
    part = folder / f".{final.name}.part"
    url = voices.MODEL_URL
    if not url.startswith("https://huggingface.co/Wespeaker/"):
        raise _Failed(OFFLINE)
    try:
        try:
            resp = _http_get(url)
        except Exception as e:  # noqa: BLE001 - offline, DNS, TLS: one sentence for all
            raise _Failed(OFFLINE) from e
        try:
            if getattr(resp, "status_code", 200) != 200 or not str(getattr(resp, "url", url)).startswith("https://"):
                raise _Failed(OFFLINE)
            h, have = hashlib.sha256(), 0
            with open(part, "wb") as out:
                try:
                    for block in resp.iter_content(CHUNK):
                        if _cancel.is_set():
                            raise _Stopped()
                        if not block:
                            continue
                        have += len(block)
                        if have > voices.MODEL_BYTES:
                            raise _Failed(DAMAGED)          # more than the pinned file: never written in full
                        out.write(block)
                        h.update(block)
                        with _lock:
                            _state["done"] = have
                except (_Stopped, _Failed):
                    raise
                except Exception as e:  # noqa: BLE001 - the connection dropped mid-file
                    raise _Failed(OFFLINE) from e
                out.flush()
                os.fsync(out.fileno())
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
        if _cancel.is_set():
            raise _Stopped()
        if have != voices.MODEL_BYTES or h.hexdigest() != voices.MODEL_SHA256:
            raise _Failed(DAMAGED)
        os.replace(part, final)
        notice_path().write_text(NOTICE + "\n", encoding="utf-8")
    finally:
        part.unlink(missing_ok=True)

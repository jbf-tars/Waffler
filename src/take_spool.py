"""The take, written to disk while it is being recorded, so a crash loses none of it.

A take lived only in memory until the key came up: the recorder's buffer, then
the WAV that ``stop()`` returns. A crash, a power cut or a force quit in the
middle of a two-minute dictation lost all of it, and nothing said so
(src/take_marker.py only covers the time after the key comes up).

Now, while a take records, what has been recorded so far goes to disk every
couple of seconds, each piece in a file of its own:

    debug_audio/spool/take-20261208-143012-a1b2c3/take.json       (how to read it)
    debug_audio/spool/take-20261208-143012-a1b2c3/seg-000001.pcm  (the first ~2 s)
    debug_audio/spool/take-20261208-143012-a1b2c3/seg-000002.pcm  ...

Each piece is written under a temporary name, flushed to the disk and only
then given its real name, so a piece is either all there or not there at all;
a power cut costs at most the last couple of seconds. When the take ends the
usual way, its words are on their way (the kept recording and the take marker
take over, src/recent_audio.py and src/take_marker.py) and the folder is
removed. A folder still here at the next start is a take that never finished:
the start-up puts its pieces back together and adds a Not sent card with Try
again (app.py ``_recover_spooled_takes``).

The rules:

  * Only with "Recent recordings" on (Settings, Privacy and data). Off,
    Waffler promises that "a dictation can't be redone or recovered", and no
    recording is written: none is spooled, and one left from before is
    deleted at the next start rather than brought back.
  * The folder holds audio and the app's name, never words. It lives inside
    the recent recordings' own folder (debug_audio/), so it is treated as
    they are: never sent anywhere, left out of the logs bundle, removed by
    "Delete them now" and by "Delete all my data".
  * Nothing here may fail a dictation: every write is best effort, and a
    take whose folder could not be made simply records as it always did.

The module knows nothing about the recorder or the app: it is handed a
function that reads what the take has recorded since a given point.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import wave
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

try:
    import recent_audio as _recent_audio
    from atomic_json import replace_with_retry as _replace
except ImportError:  # imported as src.take_spool
    from src import recent_audio as _recent_audio
    from src.atomic_json import replace_with_retry as _replace

# Inside the recent recordings' folder: the same privacy class, the same
# deletes (src/recent_audio.py, src/privacy_data.py).
DIRNAME = "spool"
MANIFEST = "take.json"
VERSION = 1
# How often what has been recorded goes to disk. A power cut loses at most
# about this much of the take.
SEGMENT_S = 2.0
# A folder older than this at start-up that still cannot be read is given up
# on (it would otherwise be tried at every start for ever).
GIVE_UP_DAYS = 7

_ID_RE = re.compile(r"^take-\d{8}-\d{6}-[0-9a-f]{6}$")
_SEG_RE = re.compile(r"^seg-(\d{6})\.pcm$")


def folder(data_dir) -> Path:
    return Path(data_dir) / _recent_audio.DIRNAME / DIRNAME


def is_valid_id(take_id) -> bool:
    return isinstance(take_id, str) and bool(_ID_RE.fullmatch(take_id))


def new_take_id(now: Optional[datetime] = None) -> str:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"take-{stamp}-{secrets.token_hex(3)}"


def _take_dir(data_dir, take_id) -> Optional[Path]:
    """The folder of ``take_id`` inside the spool, or None for a bad id."""
    if not is_valid_id(take_id):
        return None
    base = folder(data_dir)
    path = base / take_id
    try:
        if path.resolve().parent != base.resolve():
            return None
    except OSError:
        return None
    return path


def _fsync_dir(path: Path) -> None:
    """Make a rename in ``path`` durable (POSIX; Windows has no such call)."""
    if os.name == "nt":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_atomic(path: Path, data: bytes) -> None:
    """``data`` at ``path``, all of it or none: written under a temporary
    name, flushed to the disk, then renamed."""
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    # Retried for a moment: on Windows a virus scanner or the indexer holds a
    # file just written, and the rename fails with "access denied" meanwhile.
    _replace(tmp, path)
    _fsync_dir(path.parent)


class TakeSpool:
    """One take's folder and the thread that fills it.

    ``read_chunks(start)`` returns ``(session, chunks)``: the take's id in the
    recorder and the audio chunks (16-bit sample arrays, or bytes) recorded
    from chunk ``start`` on; or None once no take is being recorded. A
    different session than the first one read means a newer take has begun,
    and this spool stops: two takes are never mixed.
    """

    def __init__(self, data_dir, read_chunks: Callable, *, sample_rate: int = 16000,
                 channels: int = 1, info: Optional[dict] = None, interval: float = SEGMENT_S,
                 log: Optional[Callable[[str], None]] = None, now: Optional[datetime] = None):
        self.data_dir = Path(data_dir)
        self.take_id = new_take_id(now)
        self._read = read_chunks
        self._rate = int(sample_rate)
        self._channels = int(channels)
        self._info = dict(info or {})
        self._started_at = (now or datetime.now()).isoformat(timespec="seconds")
        self._interval = float(interval)
        self._log = log or (lambda msg: None)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._dir: Optional[Path] = None
        self._discarded = False
        self._failed = False
        self._session = None
        self._next_chunk = 0
        self._segments = 0
        self.bytes_written = 0

    # ── lifecycle ────────────────────────────────────────────────────────

    @property
    def path(self) -> Optional[Path]:
        return self._dir

    def prepare(self) -> bool:
        """Make the folder and its ``take.json``. False when it could not be
        made (the take then records as it always did), or when the take was
        already over and the spool discarded."""
        with self._lock:
            if self._discarded:
                return False
            path = _take_dir(self.data_dir, self.take_id)
            if path is None:
                return False
            try:
                path.mkdir(parents=True, exist_ok=False)
                manifest = {"version": VERSION, "sample_rate": self._rate,
                            "channels": self._channels, "sample_width": 2,
                            "started_at": self._started_at}
                for key in ("app", "app_bundle", "category"):
                    value = self._info.get(key)
                    if isinstance(value, str) and value:
                        manifest[key] = value[:120]
                _write_atomic(path / MANIFEST, json.dumps(manifest).encode("utf-8"))
            except OSError as e:
                self._log(f"[spool] the take is not written to disk ({type(e).__name__})")
                shutil.rmtree(path, ignore_errors=True)
                self._failed = True
                return False
            self._dir = path
            return True

    def start(self) -> bool:
        """Open the folder and start writing, on a thread of its own (the
        folder is made there too, so the press never waits for the disk)."""
        try:
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name=f"TakeSpool-{self.take_id[-6:]}")
            self._thread.start()
            return True
        except RuntimeError:
            return False

    def _run(self) -> None:
        if not self.prepare():
            return
        while not self._stop.wait(self._interval):
            if self.flush() is None:
                break

    def flush(self) -> Optional[int]:
        """Write what the take has recorded since the last piece. Returns the
        bytes written (0 when nothing new), or None when the take is over, a
        newer one has begun, or writing has failed: nothing more is written."""
        with self._lock:
            if self._discarded or self._failed or self._dir is None:
                return None
            try:
                got = self._read(self._next_chunk)
            except Exception:
                got = None
            if got is None:
                return None
            session, chunks = got
            if self._session is None:
                self._session = session
            elif session != self._session:
                return None
            if not chunks:
                return 0
            try:
                pcm = b"".join(c if isinstance(c, (bytes, bytearray)) else c.tobytes()
                               for c in chunks)
            except Exception:
                return 0
            self._next_chunk += len(chunks)
            if not pcm:
                return 0
            self._segments += 1
            try:
                _write_atomic(self._dir / f"seg-{self._segments:06d}.pcm", pcm)
            except OSError as e:
                # A full disk or a folder deleted under it ("Delete them
                # now"): stop writing, say so once. The take goes on.
                self._log(f"[spool] stopped writing the take to disk ({type(e).__name__})")
                self._failed = True
                return None
            self.bytes_written += len(pcm)
            return len(pcm)

    def stop(self) -> None:
        """No more pieces (the take has ended; its folder stays)."""
        self._stop.set()

    def discard(self) -> None:
        """The take is over and its words are on their way, or it was thrown
        away: stop writing and remove the folder. Safe to call more than once,
        and before the folder exists (it is then never made)."""
        self._stop.set()
        with self._lock:
            self._discarded = True
            path, self._dir = self._dir, None
        if path is not None:
            _remove_folder(path)


def _remove_folder(path: Path) -> None:
    """Remove a take's folder for good. It is renamed out of the spool's
    names first, in one step, so a folder Windows will not let go of whole (a
    virus scanner reading a piece) can never come back at the next start as a
    take that was cut short: it is only tidied away (sweep). Never raises."""
    gone = path.with_name(f".gone-{path.name}")
    try:
        os.replace(path, gone)
        path = gone
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)


def sweep(data_dir) -> int:
    """Tidy away what removing a folder left behind (a renamed folder, a
    piece's temporary file in no take): everything in the spool that is not a
    take. Returns how many went. Never raises."""
    base = folder(data_dir)
    n = 0
    try:
        entries = list(base.iterdir()) if base.is_dir() else []
    except OSError:
        return 0
    for p in entries:
        if p.is_dir() and is_valid_id(p.name):
            continue
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
            n += 1
        except OSError:
            pass
    return n


# ── Start-up: takes that never finished ───────────────────────────────────

def pending(data_dir) -> list:
    """The ids of the spooled takes on disk, oldest first."""
    base = folder(data_dir)
    if not base.is_dir():
        return []
    out = []
    for p in base.iterdir():
        if p.is_dir() and is_valid_id(p.name):
            out.append(p.name)
    return sorted(out)


def read_manifest(data_dir, take_id) -> Optional[dict]:
    path = _take_dir(data_dir, take_id)
    if path is None:
        return None
    try:
        data = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        rate = int(data.get("sample_rate", 16000))
        channels = int(data.get("channels", 1))
        width = int(data.get("sample_width", 2))
    except (TypeError, ValueError):
        return None
    if not (8000 <= rate <= 96000 and channels in (1, 2) and width == 2):
        return None
    data["sample_rate"], data["channels"], data["sample_width"] = rate, channels, width
    return data


def assemble(data_dir, take_id) -> Optional[tuple]:
    """``(wav_bytes, manifest)`` for a spooled take: its whole pieces, in
    order, as one WAV. A piece cut short by the crash (a ``.part`` file) is
    left out. None when there is no usable manifest; ``(b"", manifest)``
    when no piece was written."""
    manifest = read_manifest(data_dir, take_id)
    if manifest is None:
        return None
    path = _take_dir(data_dir, take_id)
    pieces = []
    for p in path.iterdir():
        m = _SEG_RE.fullmatch(p.name)
        if m:
            pieces.append((int(m.group(1)), p))
    frame = manifest["channels"] * manifest["sample_width"]
    pcm = bytearray()
    for _n, p in sorted(pieces):
        try:
            data = p.read_bytes()
        except OSError:
            continue
        pcm += data[:len(data) - (len(data) % frame)]
    if not pcm:
        return b"", manifest
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(manifest["channels"])
        w.setsampwidth(manifest["sample_width"])
        w.setframerate(manifest["sample_rate"])
        w.writeframes(bytes(pcm))
    return buf.getvalue(), manifest


def started_at(data_dir, take_id, manifest: Optional[dict] = None) -> str:
    """When the take began, as a Journal timestamp: the manifest's time, else
    the time in its id."""
    stamp = (manifest or {}).get("started_at")
    try:
        return datetime.fromisoformat(str(stamp)).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        pass
    try:
        return datetime.strptime(take_id[5:20], "%Y%m%d-%H%M%S").isoformat(timespec="seconds")
    except ValueError:
        return datetime.now().isoformat(timespec="seconds")


def recovery_card(data_dir, take_id, wav: bytes, manifest: dict) -> Optional[dict]:
    """Keep a spooled take's audio as a Not sent recording (``unsent/``) and
    return its Journal card: reason "interrupted", like a take the marker
    brings back (src/take_marker.py), so it waits for Try again and nothing
    is sent behind the person's back at start-up. None when the recording
    could not be written (the folder stays, for the next start)."""
    try:
        import unsent
    except ImportError:  # imported as src.take_spool
        from src import unsent
    unsent_dir = Path(data_dir) / unsent.UNSENT_DIRNAME
    try:
        unsent_dir.mkdir(parents=True, exist_ok=True)
        path = unsent.new_unsent_path(unsent_dir)
        with open(path, "xb") as f:
            f.write(wav)
    except OSError:
        return None
    return {
        "timestamp": started_at(data_dir, take_id, manifest),
        "text": "",
        "styled": unsent.STYLED_NOTE,
        "word_count": 0,
        "failed": True,
        "error": unsent.REASON_INTERRUPTED,
        "audio_path": str(path),
        "unsent_id": path.name,
        "not_sent_reason": unsent.REASON_INTERRUPTED,
        "provider_name": "",
        "will_retry": False,
    }


def seconds_of(wav: bytes, manifest: dict) -> float:
    """How long a take assembled from the spool is."""
    per_second = manifest["sample_rate"] * manifest["channels"] * manifest["sample_width"]
    return max(0.0, (len(wav) - 44) / float(per_second))


def too_old(take_id, now: Optional[datetime] = None, days: int = GIVE_UP_DAYS) -> bool:
    try:
        made = datetime.strptime(take_id[5:20], "%Y%m%d-%H%M%S")
    except ValueError:
        return True
    return ((now or datetime.now()) - made).days >= days


def remove(data_dir, take_id) -> bool:
    path = _take_dir(data_dir, take_id)
    if path is None or not path.exists():
        return False
    _remove_folder(path)
    return not path.exists()


def delete_all(data_dir, keep=()) -> int:
    """Remove every spooled take except those in ``keep`` (a take still being
    recorded). Returns how many went. Stray files in the spool go too."""
    base = folder(data_dir)
    if not base.is_dir():
        return 0
    n = 0
    for p in list(base.iterdir()):
        if p.name in keep:
            continue
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            if not p.exists() and is_valid_id(p.name):
                n += 1
        else:
            try:
                p.unlink()
            except OSError:
                pass
    return n

"""What the app can do, in one place: the API, the window and the tests all
drive this."""
from __future__ import annotations

import shutil
import socket
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

from . import audio_decode, audioproc, llm, speakers, team_space, tidy_lines
from .audioproc import RATE
from .paths import audio_dir, data_dir, remove_audio
from .paths import safe_note_id
from .recorder import (_CHUNK, CHUNK_MAX_S, CHUNK_MIN_S, PART_SET_ASIDE, WAITING, Recorder, _Job, _move_into,
                       _stem, failure_text, finish_waiting, held_dir, retranscribe, retry_aside, save_chunks,
                       waiting_files)
from .store import Store
from .transcribe import SPEECH_NEEDS_SETUP, TranscribeError


# What a meeting says when Waffler closed while it was being recorded. It
# stays once the meeting is finished: the recording stops there.
INTERRUPTED_START = "Waffler closed while this was recording."
INTERRUPTED = INTERRUPTED_START + " Everything up to {at} was saved."
# A recording of at least this long in which nothing with a voice was ever
# heard says so, rather than looking like a note nobody recorded.
NO_SPEECH_AFTER_S = 5.0
NO_SPEECH = ("No speech was heard in this recording. If someone spoke, check that the microphone "
             "isn't muted and that the right one is chosen.")
# The same when some sound was kept (a quiet room, the computer's own sound) but
# no words came from it. It used to say nothing: a meeting whose microphone was
# dead was "Untitled" and empty everywhere, with its audio still here (17 Dec 2026).
NO_WORDS = ("No words were found in this recording. Its audio is kept on this computer. If someone "
            "spoke, check that the right microphone is chosen, then try Transcribe again.")
DAMAGED_DB = ("Waffler's meetings database was damaged, so a new one was started. The old one is "
              "kept in the meetings folder as {name}; your recordings' audio is where it was.")
# "Transcribe again" for audio that now comes back with no words although
# someone speaks in it (transcribe.EMPTY_ANSWER): nothing waits and nothing is
# tried again by itself, so the meeting says only what is true.
EMPTY_AGAIN = ("Part of this meeting came back with no words, so it wasn't written down again. "
               "The transcript is as it was; try again later.")


def is_transcript_error(text: str) -> bool:
    """Is this a meeting's error about its audio not being written down yet
    (a failed or waiting transcription, audio not yet saved)? Those stop
    being true once the whole transcript is in. Errors about the notes, and
    "Waffler closed while this was recording", are not."""
    if not text or text.startswith(INTERRUPTED_START):
        return False
    from . import recorder, transcribe
    return text in (WAITING, NO_WORDS, NO_SPEECH, recorder.UNSAVED, SPEECH_NEEDS_SETUP, transcribe.PLUS_DOWN, EMPTY_AGAIN) \
        or text in transcribe.FAILURE_MESSAGES \
        or text.startswith(("Transcription failed (", "Couldn't finish this meeting:",
                            "On-device transcription failed"))


def _take_tail(tail: Path, wait: Path) -> None:
    """A ".tail" becomes a chunk waiting to be written down. On Windows one
    another program has open cannot be renamed, but can still be read: its
    audio is copied instead, and the .tail, beside its chunk now, is removed
    at a later start (Service._drop_old_tails)."""
    try:
        tail.replace(wait)
        return
    except OSError:
        pass
    tmp = wait.with_name(wait.name + ".tmp")
    shutil.copyfile(tail, tmp)
    tmp.replace(wait)
    try:
        tail.unlink()
    except OSError:
        pass


def _clock_text(seconds: float) -> str:
    """1:02:03 or 4:05, as a meeting's length is shown."""
    s = int(max(0, seconds))
    h, m, sec = s // 3600, s // 60 % 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def network_up() -> bool:
    """Does this computer have a way out to the internet? Asks the system
    for a route only: nothing is sent. Never raises."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 53))
            return s.getsockname()[0] not in ("0.0.0.0", "127.0.0.1")
    except OSError:
        return False


def _when(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%A %d %B %Y, %H:%M")
    except ValueError:
        return ""


class Service:
    # Every Service not yet closed, so tests/conftest.py can close the ones a
    # test made (close() stops their threads). The app never closes one.
    _open: "set[Service]" = set()

    def __init__(self, store: Store | None = None, source_factory=None,
                 transcribe_backend=None, llm_backend=None, live_backend=None):
        self._closed = threading.Event()
        self._loops: list[threading.Thread] = []      # the retry and sync loops, for close()
        self.notices: list[str] = []                   # said with the recorder's warnings (state())
        self.store = store or self._open_store()
        self.llm_backend = llm_backend
        self.transcribe_backend = transcribe_backend
        self._name_the_microphone()
        held = self._take_held()                   # first: a meeting cut short may have audio there
        interrupted = self._take_interrupted()
        self._drop_old_tails()
        self._note_waiting()
        self.recorder = Recorder(self.store, source_factory=source_factory,
                                 transcribe_backend=transcribe_backend, on_idle=self._after_recording,
                                 on_stuck=self._schedule_retry, on_warning=self._changed)
        self.recorder.adopt_held(held)             # still no room for these: the recorder keeps trying
        # Live words (live.py): what is said, on the page within a couple of
        # seconds, a draft beside the transcript that is never stored.
        # `live_backend(audio, language)` stands in for the engine (tests).
        from .live import LiveWords
        self.live = LiveWords(self.store, pending=lambda: self.recorder._pending > 0, backend=live_backend)
        self.recorder.live = self.live
        # Called when something the page shows changes on its own (a warning
        # during a recording): src/meetings_ctl.py passes the app's.
        self.on_change = None
        # Retries (start_retry_loop): the clock and the network check are
        # replaced in tests.
        self.clock = time.time
        self.network_up = network_up
        self._retry_loop: threading.Thread | None = None
        self._retry_wake = threading.Event()
        self._enhancing: set[str] = set()
        self._asked_again: set[str] = set()      # "Try again" pressed while its notes were being written
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        for note_id in interrupted:                # finished in the background, as a recording would be
            self.recorder.finish_later(note_id)
        # Waffler's account (src/meetings_ctl.py): a function given the store
        # that syncs with the signed-in account, and does nothing when nobody
        # is signed in. The hub setting below is separate and still works.
        self.account_sync = None
        Service._open.add(self)

    def close(self, timeout: float = 10.0) -> None:
        """Stop this engine's threads: the retry and sync loops end, and the
        recorder stops (Recorder.close: a recording is stopped and what waits
        is written down, for up to `timeout` seconds). Safe to call twice.

        For tests: tests/conftest.py closes every Service a test made, so no
        thread outlives its test and acts on the next one's data folder. Not
        called by the app: its shutdown (MeetingsController.shutdown, from
        src/safe_exit.py) deliberately does not wait for the transcriber, and
        the process ending stops these daemon threads."""
        if self._closed.is_set():
            return
        self._closed.set()
        Service._open.discard(self)
        self._retry_wake.set()                         # a waiting retry loop sees close at once
        for loop in self._loops:
            if loop is not threading.current_thread():
                loop.join(timeout=2.0)
        close = getattr(self.recorder, "close", None)  # a test's stand-in recorder may have none
        if close is not None:
            close(timeout)
        live = getattr(self, "live", None)
        if live is not None:
            live.close()

    def _open_store(self) -> Store:
        """The meetings database. One that is damaged ("file is not a
        database", "malformed") is kept beside a new one, with its -wal and
        -shm (meetings.db.damaged-<time>: what it holds may still be
        recovered), so meetings record again; the person is told. A database
        that is busy or cannot be read for any other reason is never moved:
        that error goes on."""
        try:
            return Store()
        except sqlite3.DatabaseError as e:
            text = str(e).lower()
            if "not a database" not in text and "malformed" not in text:
                raise
            db = data_dir() / "meetings.db"
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            for end in ("", "-wal", "-shm"):
                part = db.with_name(db.name + end)
                if part.exists():
                    part.replace(db.with_name(f"{db.name}.damaged-{stamp}{end}"))
            self.notices.append(DAMAGED_DB.format(name=f"{db.name}.damaged-{stamp}"))
            return Store()

    def _name_the_microphone(self) -> None:
        """Until 2 Dec 2026 the meeting's microphone was kept as a PortAudio
        index, which can name another microphone once devices come and go.
        One kept that way becomes the name of the microphone at that index
        now (most likely the one chosen), or the system's default when the
        index names nothing. Never raises."""
        try:
            chosen = self.store.settings().get("mic_device")
            if isinstance(chosen, bool) or not isinstance(chosen, int):
                return
            from . import recorder
            names = {m.get("id"): m.get("name") for m in recorder.list_microphones()}
            self.store.set_settings({"mic_device": names.get(chosen) or ""})
        except Exception:  # noqa: BLE001
            pass

    def _take_held(self) -> list:
        """Audio the recorder held in the system's temporary folder (the
        disk was full, recorder.held_dir) when Waffler closed: moved into its
        meeting's folder now, as a chunk waiting to be written down. One
        already there (Waffler closed between copying it and removing the
        copy) just goes; one of a deleted meeting goes with it, and so does
        one of a meeting that is not there at all (Delete all my data leaves
        no tombstone: moved in, it would be audio nobody sees or deletes);
        a half-saved one (.tmp) goes. Returns the files that still cannot be
        moved (no room yet), for the recorder to keep trying. Never raises."""
        left = []
        try:
            root = held_dir()
            if not root.is_dir():
                return left
            for f in sorted(root.glob("*/*")):
                try:
                    if f.name.endswith(".tmp"):
                        f.unlink(missing_ok=True)
                        continue
                    if not _CHUNK.match(f.name):
                        continue
                    note_id = safe_note_id(f.parent.name)
                    note = self.store.get_note(note_id)
                    if not note or note["deleted"]:
                        f.unlink(missing_ok=True)
                        continue
                    folder = audio_dir(note_id)
                    stem = _stem(f)
                    if (folder / (stem + ".flac")).exists() or (folder / (stem + ".wait.flac")).exists():
                        f.unlink(missing_ok=True)
                        continue
                    _move_into(f, folder / (stem + ".wait.flac"))
                except ValueError:
                    continue                           # not a meeting's folder: left alone
                except OSError:
                    left.append(f)                     # no room yet
            for d in root.iterdir():
                try:
                    if d.is_dir() and not any(d.iterdir()):
                        d.rmdir()
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            pass
        return left

    def _take_interrupted(self) -> list[str]:
        """Meetings Waffler closed in the middle of (recording, or being
        written down): made ready to be finished, never just called ready.
        Their audio still on its way to disk is taken as it is, their
        recording is ended at the length of what was saved, and a meeting
        cut short says so. Returns their ids, to finish. Never raises."""
        try:
            notes = self.store.interrupted_notes()
        except Exception:  # noqa: BLE001
            return []
        out = []
        for note_id, status in notes:
            try:
                out.append(self._recover(note_id, status))
            except Exception:  # noqa: BLE001 - finished all the same; at worst its length is off
                self.store.update_note(note_id, status="processing", touch=False)
                out.append(note_id)
        return out

    def _recover(self, note_id: str, status: str) -> str:
        import soundfile as sf
        folder = audio_dir(note_id)
        for tmp in folder.glob("*.tmp"):           # a file cut off as it was written
            try:
                tmp.unlink(missing_ok=True)
            except OSError:                        # held open (Windows): a later start
                pass
        for tail in folder.glob("s*_*.tail"):      # what was heard after the last chunk
            stem = tail.name[:-len(".tail")]
            try:
                if (folder / (stem + ".flac")).exists() or (folder / (stem + ".wait.flac")).exists():
                    tail.unlink(missing_ok=True)   # already in a chunk
                else:
                    _take_tail(tail, folder / (stem + ".wait.flac"))
            except OSError:                        # not even readable: the rest is recovered all the same
                pass
        segments = self.store.segments(note_id)
        end = max([s["end_s"] for s in segments] or [0.0])
        # A plain chunk with no record of being written down waits again:
        #  * "Transcribe again" removed the old lines and Waffler closed before
        #    the new ones were all in (rewrites): every chunk not yet back, in
        #    whichever recording of the meeting it is;
        #  * otherwise only in the last recording, and only with no lines in
        #    its time (saved before it was sent, by Waffler before .wait
        #    files): an earlier recording was finished, and a chunk of it with
        #    no lines had none (its words were dropped as echo, say).
        rewriting = self.store.rewriting(note_id)
        last_n = self.store.db.execute("SELECT max(n) FROM sessions WHERE note_id=?",
                                       (note_id,)).fetchone()[0]
        written = self.store.chunks_written(note_id, [f.name[:-len(".flac")] for f in folder.glob("s*_*.flac")])
        for f in folder.glob("s*_*.flac"):
            m = _CHUNK.match(f.name)
            if not m:
                continue
            start, source = int(m.group(2)) / 1000, m.group(3)
            try:
                info = sf.info(str(f))
                length = info.frames / info.samplerate
            except Exception:  # noqa: BLE001
                length = 0.0
            end = max(end, start + length)
            if m.group(4) or f.name[:-len(".flac")] in written:
                continue
            if rewriting or (int(m.group(1)) == last_n and not any(
                    s["source"] == source and s["start_s"] < start + length and s["end_s"] > start
                    for s in segments)):
                f.replace(f.with_name(f.name[:-len(".flac")] + ".wait.flac"))
        if rewriting:
            self.store.rewrite_done(note_id)           # what is left waits on disk now
        open_sessions = self.store.open_sessions(note_id)
        note = self.store.get_note(note_id) or {}
        cut_short = status == "recording" or bool(open_sessions)
        fields = {"status": "processing"}
        if cut_short:
            duration = max(end, note.get("duration_s") or 0.0)
            for sid in open_sessions:
                self.store.end_session(sid, note_id, duration)
            fields["error"] = INTERRUPTED.format(at=_clock_text(duration))
        self.store.update_note(note_id, touch=False, **fields)
        return note_id

    def _drop_old_tails(self) -> None:
        """A ".tail", or the ".tail.tmp" saving one left, beside the chunk
        that holds its audio (Windows would not let it be deleted at the
        time): removed now. A ".tail" with no such chunk holds audio that is
        nowhere else (its chunk was only in memory when Waffler closed: a
        full disk): it waits to be written down, as after a crash. Nothing
        is being recorded yet, so no tail here is still being written.
        Never raises."""
        try:
            for tail in (data_dir() / "audio").glob("*/s*_*.tail*"):
                if not tail.name.endswith((".tail", ".tail.tmp")):
                    continue
                stem = tail.name[:tail.name.rindex(".tail")]
                try:
                    if (tail.parent / (stem + ".flac")).exists() or (tail.parent / (stem + ".wait.flac")).exists():
                        tail.unlink(missing_ok=True)
                    elif tail.name.endswith(".tail"):
                        _take_tail(tail, tail.parent / (stem + ".wait.flac"))
                except OSError:
                    pass                           # still held: next start
        except Exception:  # noqa: BLE001
            pass

    def _note_waiting(self) -> None:
        """A meeting whose audio was still waiting to be written down when
        Waffler closed (Waffler Plus takes a meeting once it has ended) says
        so, which is what offers to try again. Never raises."""
        try:
            for folder in {f.parent for f in (data_dir() / "audio").glob("*/s*_*.wait.flac")}:
                note = self.store.get_note(folder.name)
                if note and not note["deleted"] and not note["error"]:
                    self.store.update_note(note["id"], error=WAITING, touch=False)
        except Exception:
            pass

    # ── sync ────────────────────────────────────────────────────────────────
    def _sync_round(self) -> None:
        """One round with the account and with the hub, whichever is set up.
        Call with _sync_lock held. Never raises."""
        account = self.account_sync
        if account is not None:
            try:
                account(self.store)
            except Exception:
                pass                       # it keeps its own record of what went wrong
        try:
            from . import keys, sync
            if self.store.settings().get("hub_url") and keys.get_key("hub"):
                sync.sync_with_hub(self.store)
        except Exception:
            pass                           # offline or hub down: the next round will catch up

    def sync_soon(self) -> None:
        """Sync in the background with the account and the hub, whichever is
        set up. Returns at once and never raises: recording never waits on it."""
        if self._closed.is_set():
            return

        def run():
            if not self._sync_lock.acquire(blocking=False):
                return                     # a round is running: it will carry this change, or the next will
            try:
                self._sync_round()
            finally:
                self._sync_lock.release()
        threading.Thread(target=run, daemon=True, name="natter-sync").start()

    def sync_now(self, wait_s: float = 90.0) -> bool:
        """A round now, on the caller's thread ("Sync now"). False when a
        round already running did not finish in `wait_s`."""
        if not self._sync_lock.acquire(timeout=wait_s):
            return False
        try:
            self._sync_round()
        finally:
            self._sync_lock.release()
        return True

    def start_auto_sync(self, every_s: float = 120.0) -> None:
        def loop():
            while not self._closed.is_set():
                self.sync_soon()
                self._closed.wait(every_s)             # close() ends the wait at once
        t = threading.Thread(target=loop, daemon=True, name="natter-autosync")
        self._loops.append(t)
        t.start()

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                pass

    # ── trying again by itself ──────────────────────────────────────────────
    def _schedule_retry(self, note_id: str) -> None:
        """A meeting could not be finished (a part not written down, notes not
        written): it is tried again later, by itself. Never raises."""
        try:
            self.store.schedule_retry(note_id, self.clock())
        except Exception:  # noqa: BLE001
            pass

    def _retry_done(self, note_id: str) -> None:
        try:
            self.store.clear_retry(note_id)
        except Exception:  # noqa: BLE001
            pass

    def _waiting_notes(self) -> list[str]:
        """Meetings with audio still waiting to be written down."""
        try:
            return sorted({f.parent.name for f in (data_dir() / "audio").glob("*/s*_*.wait.flac")})
        except OSError:
            return []

    def retry_due(self, everything: bool = False) -> int:
        """Try again each meeting whose next try is due (`everything`: all of
        them, and any with audio still waiting, as at start or when the
        network is back). Returns how many were tried. Never raises."""
        try:
            now = self.clock()
            booked = self.store.retries()
            ids = [i for i, r in booked.items() if everything or r["next_at"] <= now]
            if everything:
                ids += [i for i in self._waiting_notes() if i not in ids]
        except Exception:  # noqa: BLE001
            return 0
        return sum(self._retry(note_id) for note_id in ids)

    def _retry(self, note_id: str) -> bool:
        try:
            note = self.store.get_note(note_id)
            if not note or note["deleted"]:
                self._retry_done(note_id)
                return False
            state = self.recorder.state()
            if (state["recording"] and state["note_id"] == note_id) or note["status"] == "processing" \
                    or note_id in self.recorder._finishing or note_id in self._enhancing:
                return False                       # being worked on now
            if self.recorder.unsaved(note_id, waiting_only=True):
                return False                       # part of it is only in memory: finished once it is saved
            if waiting_files(note_id):
                try:
                    with self.recorder._parts_lock:
                        finish_waiting(self.store, note_id, backend=self.transcribe_backend,
                                       progress=self.recorder.say_part(note_id))
                except Exception as e:  # noqa: BLE001
                    self._schedule_retry(note_id)      # booked before it is said to have failed
                    self.store.update_note(note_id, touch=False, error=failure_text(e))
                    return True
                finally:
                    self.recorder.progress.pop(note_id, None)
            self._after_recording(note_id)         # notes now; books another try itself if they fail
            return True
        except Exception:  # noqa: BLE001
            self._schedule_retry(note_id)
            return True

    def retry_soon(self) -> None:
        """Try everything waiting now (the network is back, say)."""
        self._wake_all = True
        self._retry_wake.set()

    def start_retry_loop(self, every_s: float = 30.0) -> None:
        """From now on, meetings that could not be finished are tried again
        by themselves: at once, then when each is due, and all at once when
        the network comes back. One loop; asking again changes nothing."""
        if self._retry_loop is not None:
            return
        self._wake_all = False

        def loop():
            was_up = self.network_up()
            self.retry_due(everything=was_up)
            while not self._closed.is_set():
                self._retry_wake.wait(every_s)
                self._retry_wake.clear()
                if self._closed.is_set():
                    return
                everything, self._wake_all = self._wake_all, False
                try:
                    if not self.store.retries() and not everything:
                        continue
                    up = self.network_up()
                    everything = everything or (up and not was_up)
                    was_up = up
                except Exception:  # noqa: BLE001
                    pass
                self.retry_due(everything=everything)
        self._retry_loop = threading.Thread(target=loop, daemon=True, name="natter-retry")
        self._loops.append(self._retry_loop)
        self._retry_loop.start()

    # ── recording ───────────────────────────────────────────────────────────
    def start_recording(self, note_id: str | None = None, template_id: str | None = None,
                        space: str = "", added_by: str = "", added_by_id: str = "") -> dict:
        """Start a new note, or resume an existing one (new audio continues its transcript).
        A new note is made in `space` ("team": the person's team, added by
        `added_by`), and stays there; one resumed stays where it is."""
        if self.recorder.state()["recording"]:
            raise RuntimeError("Already recording.")
        if note_id:
            note = self.store.get_note(note_id)
            if not note or note["deleted"]:
                raise KeyError(note_id)
        else:
            note = self.store.create_note(template_id=template_id or "general", space=space,
                                          added_by=added_by, added_by_id=added_by_id)
            if note["space"] == team_space.TEAM:
                team_space.recorded(self.store, note["id"])       # nothing of it goes there before that is checked
        try:
            self.recorder.start(note["id"])
        except Exception:
            if not note_id:                      # don't leave an empty note behind
                with self.store._write:
                    self.store.db.execute("DELETE FROM notes WHERE id=?", (note["id"],))
                    self.store.db.execute("DELETE FROM notes_fts WHERE note_id=?", (note["id"],))
            raise
        return self.store.get_note(note["id"])

    def stop_recording(self) -> dict:
        note_id = self.recorder.state()["note_id"]
        self.recorder.stop()
        return self.store.get_note(note_id) if note_id else {}

    def _after_recording(self, note_id: str) -> None:
        """A meeting's transcript is whole (nothing waits to be written down):
        its notes now. An error about its audio not being written down yet is
        no longer true, so it goes; one saying Waffler closed during it stays."""
        note = self.store.get_note(note_id)
        if not note or note["deleted"]:
            # Deleted while it was still being written down: what the
            # recorder saved since then goes too.
            self.delete_audio(note_id)
            return
        state = self.recorder.state()
        if state.get("recording") and state.get("note_id") == note_id:
            return                                # resumed meanwhile: finished again when that recording stops
        speakers.settle(self.store, note_id)      # voices that are one joined, numbered 1, 2, 3
        has_text = bool(self.store.segments(note_id))
        settings = self.store.settings()
        error = "" if is_transcript_error(note["error"]) else note["error"]
        if has_text and settings.get("auto_enhance", True):
            if self.llm_backend is None and not llm.can_write(settings):
                # No key (Waffler used on this computer only, say): the
                # meeting is finished with its transcript and one plain line
                # where the notes would be. Nothing is asked, nothing fails,
                # and no error still true is covered up.
                self._retry_done(note_id)
                self.store.update_note(note_id, status="ready", error=error or llm.NOTES_NEED_KEY)
                self.sync_soon()
                return
            if error != note["error"]:
                self.store.update_note(note_id, touch=False, error=error)
            self._enhance(note_id, written_down=True)
        else:
            if not has_text and not error and (note.get("duration_s") or 0) >= NO_SPEECH_AFTER_S:
                # Recorded, with no words to show for it: the page would
                # otherwise say "Nothing recorded on this note yet".
                error = NO_WORDS if self.has_audio(note_id) else \
                    NO_SPEECH if settings.get("keep_audio", True) else ""
            self._retry_done(note_id)
            self.store.update_note(note_id, status="ready", error=error)

    def state(self) -> dict:
        state = self.recorder.state()
        if self.notices:
            state["warnings"] = list(self.notices) + list(state.get("warnings") or [])
        return state

    # ── notes from audio already recorded (import, phone upload) ────────────
    def ingest_audio(self, note_id: str, audio: np.ndarray, source: str = "mic") -> None:
        session = self.store.start_session(note_id)
        self.store.update_note(note_id, status="processing", error="")
        pos, total = 0, len(audio)
        rec = self.recorder
        rec._finishing.add(note_id)
        while pos < total:
            window = audio[pos:pos + int(CHUNK_MAX_S * RATE)]
            n = len(window) if len(window) < CHUNK_MAX_S * RATE else \
                audioproc.quiet_cut(window, CHUNK_MIN_S, CHUNK_MAX_S)
            start_s = session["offset_s"] + pos / RATE
            # Each chunk is a file before it is a job, as for a recording.
            files, unsaved = save_chunks(note_id, session["n"], start_s, {source: audio[pos:pos + n]})
            if files or unsaved:
                rec._queue(_Job(note_id, session["n"], start_s, files, unsaved))
            pos += n
        self.store.end_session(session["id"], note_id, session["offset_s"] + total / RATE)
        rec._jobs.put(("done", note_id))

    def ingest_file(self, path: str | Path, note_id: str | None = None, title: str = "") -> dict:
        """Any audio file → a note (or more audio on an existing note)."""
        audio = load_any_audio(Path(path))
        note = self.store.get_note(note_id) if note_id else self.store.create_note(
            title=title, template_id="voice-note")
        if not note:
            raise KeyError(note_id)
        self.ingest_audio(note["id"], audio)
        return self.store.get_note(note["id"])

    # ── AI ──────────────────────────────────────────────────────────────────
    def enhance(self, note_id: str, template_id: str | None = None, wait: bool = False) -> dict:
        note = self.store.get_note(note_id)
        if not note:
            raise KeyError(note_id)
        if template_id:
            self.store.update_note(note_id, template_id=template_id)
        self.store.update_note(note_id, status="processing", error="", touch=False)
        # Asked for by the person ("Try again", "Write notes"): a part set
        # aside is sent again first (only that part), then the notes.
        if wait:
            self._enhance(note_id, again=True)
            while note_id in self._enhancing and not self._closed.wait(0.02):
                pass                           # they were being written already: until those are done, and this
        else:
            threading.Thread(target=self._enhance, args=(note_id,), kwargs={"again": True}, daemon=True).start()
        return self.store.get_note(note_id)

    def _ask_writer(self, settings: dict, system: str, user: str, fall_back: bool = True) -> str:
        """One reply from whatever writes this meeting's notes (a key,
        Waffler Plus, the model on this computer), with no chance in its
        choice of words where the writer has that setting."""
        return llm.complete(system, [{"role": "user", "content": user}], settings, max_tokens=8000,
                            backend=self.llm_backend, effort="low", background=True, temperature=0.0,
                            fall_back=fall_back)

    def _lines_after_notes(self) -> bool:
        """Is the writer the model on this computer? It is slow where there
        is no graphics card (measured on a PC: about two minutes for sixty
        lines, a quarter of an hour for an hour's meeting), so there the
        notes are written first and the lines tidied behind them. Any other
        writer takes a second or two a request and goes first, so the notes
        are written from the tidied lines."""
        if self.llm_backend is not None:
            return False
        try:
            return llm.resolve_provider(self.store.settings()) == "local"
        except Exception:  # noqa: BLE001
            return False

    def _other_writer_now(self) -> bool:
        """Is something other than Waffler Plus the writer just now (Plus
        resting after a fault on its side, with a writer here)?"""
        try:
            return self.llm_backend is None and llm.resolve_provider(self.store.settings()) != "plus"
        except Exception:  # noqa: BLE001
            return False

    def _tidy_lines(self, note_id: str, fall_back: bool = True) -> bool:
        """Capitals and punctuation for the transcript's lines, by the notes'
        writer, and never a changed word (tidy_lines.py). With no writer
        nobody is asked. Never raises: the notes come next whatever happens.

        True when it stopped because Waffler Plus failed on its own side:
        with `fall_back` False that is not passed to another writer here
        (the model on this computer can take a quarter of an hour over an
        hour's lines, and the notes come first), and the lines can be tidied
        again after the notes, by the writer Plus is resting for."""
        down = []

        def write(system, user):
            try:
                return self._ask_writer(settings, system, user, fall_back=fall_back)
            except llm.LLMError as e:
                if e.kind == "plus_down":
                    down.append(e)
                raise
        try:
            settings = self.store.settings()
            if self.llm_backend is None and not llm.can_write(settings):
                return False
            tidy_lines.tidy(self.store.segments(note_id), write,
                            lambda changes: self.store.retext_segments(note_id, changes))
        except Exception:  # noqa: BLE001
            pass
        return bool(down)

    def _enhance(self, note_id: str, written_down: bool = False, again: bool = False) -> None:
        """`written_down`: the transcript has just been made (a recording
        ended, a file came in, it was written down again). `again`: the
        person asked ("Try again"): the parts set aside are sent again.

        One at a time for a meeting. A part is said to be missing before the
        notes of the rest are written, so "Try again" can be pressed while
        they are: it is done after them, not dropped."""
        with self._lock:
            if note_id in self._enhancing:
                if again:
                    self._asked_again.add(note_id)
                return
            self._enhancing.add(note_id)
        over = False
        try:
            while not over:
                self._enhance_once(note_id, written_down, again)
                left = bool(self.store.aside(note_id)) and not self._closed.is_set()
                with self._lock:
                    asked = note_id in self._asked_again
                    self._asked_again.discard(note_id)
                    if not (asked and left):       # looked at and let go in one step: no press falls between
                        self._enhancing.discard(note_id)
                        over = True
                if not over:
                    self.store.update_note(note_id, status="processing", error="", touch=False)
                    written_down, again = False, True
        finally:
            if not over:                           # something went wrong: not left as being written for ever
                with self._lock:
                    self._enhancing.discard(note_id)
            self.sync_soon()

    def _enhance_once(self, note_id: str, written_down: bool, again: bool) -> None:
        try:
            if again and self.store.aside(note_id):
                retry_aside(self.store, note_id)         # just those parts wait again
            if waiting_files(note_id):
                # Audio that has not been written down yet (a part Waffler
                # Plus did not take): that first, then notes from all of it.
                finish_waiting(self.store, note_id, backend=self.transcribe_backend,
                               progress=self.recorder.say_part(note_id))
                written_down = True
            note = self.store.get_note(note_id)
            # The lines are tidied once, when the transcript is new, or with
            # the meeting's first notes (written down before there was a
            # writer). Not each time the notes are written again: a line that
            # runs on still starts small after it, and would be sent for ever.
            tidy = written_down or not note["summary"]
            after = tidy and self._lines_after_notes()
            plus_stopped = False
            if tidy and not after:
                # Plus failing here on its own side: the lines wait for the
                # notes, then go to the writer Plus rests for (below).
                plus_stopped = self._tidy_lines(note_id, fall_back=False)
            template = self.store.template(note["template_id"])
            from . import links            # notes that say which transcript lines they came from
            title, notes = links.write_linked_notes(
                self.store, note_id, note["my_notes"], template["prompt"],
                self.store.settings(), backend=self.llm_backend, when=_when(note["created_at"]))
            # The transcript is whole: no error is left, but a meeting cut
            # short by Waffler closing still says where it stops.
            kept = note["error"] if note["error"].startswith(INTERRUPTED_START) else \
                PART_SET_ASIDE if self.store.aside(note_id) else ""
            fields = {"summary": notes, "status": "ready", "error": kept}
            if title and not note["title_locked"]:
                fields["title"] = title
            # Cleared first: naming the speakers below can take a while, and
            # Waffler closed in it would write the same notes again.
            self._retry_done(note_id)
            self.store.update_note(note_id, **fields)
            self._suggest_names(note_id)
            try:                           # Loose Ends (src/loose_ends_app.py): "Me" lines and next steps, on its own thread
                import loose_ends_app
                loose_ends_app.after_meeting(self.store, note_id)
            except Exception:  # noqa: BLE001 - never touches the meeting
                pass
            if after or (plus_stopped and self._other_writer_now()):
                self._tidy_lines(note_id)
        except Exception as e:  # noqa: BLE001
            if isinstance(e, llm.LLMError) and e.kind == "plus_down":
                # Nothing else here writes: the transcript waits. The month used up says so itself.
                msg = str(e) if str(e) in llm._account().PLUS_USED_UP_SAID else llm.NOTES_PLUS_DOWN
            elif isinstance(e, (llm.LLMError, TranscribeError)):
                msg = str(e)
            else:
                msg = f"Couldn't write notes ({type(e).__name__})."
            self._schedule_retry(note_id)              # tried again by itself, later: booked before it is said to be over
            self.store.update_note(note_id, status="ready", error=msg)
        finally:
            self.recorder.progress.pop(note_id, None)

    def _suggest_names(self, note_id: str) -> None:
        """Names for "Speaker 1", "Speaker 2" from what was said, by the
        notes' writer (speakers.py): only offered, never applied. Not by the
        model on this computer, which can take minutes over a long meeting.
        Never raises."""
        try:
            if self._lines_after_notes():
                return
            settings = self.store.settings()
            speakers.suggest_from_transcript(
                self.store, note_id, lambda system, user: self._ask_writer(settings, system, user, fall_back=False))
        except Exception:  # noqa: BLE001
            pass

    def ask(self, question: str, note_id: str | None = None, history: list | None = None,
            extra: str = "", on_text=None, cite: bool = False) -> dict:
        """`extra`: more material to answer from, besides the notes (Waffler
        passes the person's dictations when they ask across everything).
        Across all meetings: ask_all.py (`cite`: the answer points at moments)."""
        if not note_id:
            from . import ask_all
            return ask_all.ask(self, question, history, extra=extra, on_text=on_text, cite=cite)
        note = self.store.get_note(note_id)
        if not note:
            raise KeyError(note_id)
        context = self._note_material(note)
        sources = [{"id": note["id"], "title": note["title"]}]
        settings = self.store.settings()
        if self.llm_backend is None and not llm.can_write(settings):
            raise llm.LLMError(llm.ASK_NEEDS_KEY, "no_key")
        answer = llm.ask(question, context, history or [], settings,
                         backend=self.llm_backend,
                         on_text=on_text)
        return {"answer": answer, "sources": sources}

    def _note_material(self, note: dict, transcript: bool = True) -> str:
        parts = [f"## Note: {note['title'] or 'Untitled'} ({_when(note['created_at'])})"]
        if note["summary"]:
            parts.append("Notes:\n" + note["summary"])
        if note["my_notes"].strip():
            parts.append("Typed by me:\n" + note["my_notes"])
        text = self.store.transcript_text(note["id"])
        if text and (transcript or not note["summary"]):
            parts.append("Transcript:\n" + text)
        return "\n\n".join(parts)

    def retranscribe(self, note_id: str) -> dict:
        self.store.update_note(note_id, status="processing", error="", touch=False)

        def run():
            try:
                retranscribe(self.store, note_id, backend=self.transcribe_backend,
                             progress=self.recorder.say_part(note_id))
                self.recorder.progress.pop(note_id, None)      # written down: the notes are next
                self._after_recording(note_id)
            except Exception as e:  # noqa: BLE001
                # Nothing set up to write it down is a state, not a failure
                # (as for an import): the audio is kept, the page says what to do.
                setup = isinstance(e, TranscribeError) and e.kind in ("no_key", "no_local")
                empty = isinstance(e, TranscribeError) and e.kind == "empty" and not waiting_files(note_id)
                # What is left is put back and its next try booked before the
                # meeting is said to be over: never one without the other.
                try:
                    if self.store.rewriting(note_id):
                        self._requeue_rewrite(note_id)  # old lines gone, new ones not all in
                except Exception:  # noqa: BLE001
                    pass
                if waiting_files(note_id):
                    self._schedule_retry(note_id)      # the rest is written down by itself, later
                self.store.update_note(note_id, status="ready",
                                       error=SPEECH_NEEDS_SETUP if setup else EMPTY_AGAIN if empty else str(e))
            finally:
                self.recorder.progress.pop(note_id, None)
        threading.Thread(target=run, daemon=True).start()
        return self.store.get_note(note_id)

    def find_speakers(self, note_id: str) -> int:
        """The person asks for this meeting's speakers to be found again from
        its kept audio (recorder.find_speakers_again): the notes stay as they
        are; rewriting them is the person's choice. Returns how many people
        the microphone holds. Raises KeyError (no such note), ValueError
        (still being recorded or written down) or FileNotFoundError (no
        microphone audio kept)."""
        note = self.store.get_note(note_id)
        if not note or note["deleted"]:
            raise KeyError(note_id)
        state = self.recorder.state()
        if (state.get("recording") and state.get("note_id") == note_id) or note["status"] == "processing" \
                or self.recorder.busy(note_id):
            raise ValueError("This meeting is still being written down.")
        from .recorder import find_speakers_again
        found = find_speakers_again(self.store, note_id)
        self.sync_soon()
        return found

    def _requeue_rewrite(self, note_id: str) -> None:
        """A transcript being made again failed after its old lines went:
        every chunk whose new lines are not in waits again, so the retry
        loop finishes it, instead of the meeting keeping half a transcript."""
        folder = audio_dir(note_id)
        plain = [f for f in folder.glob("s*_*.flac") if _CHUNK.match(f.name) and not f.name.endswith(".wait.flac")]
        written = self.store.chunks_written(note_id, [f.name[:-len(".flac")] for f in plain])
        for f in plain:
            if f.name[:-len(".flac")] not in written:
                f.replace(f.with_name(f.name[:-len(".flac")] + ".wait.flac"))
        self.store.rewrite_done(note_id)

    def delete_audio(self, note_id: str) -> None:
        remove_audio(note_id)                      # refuses anything that is not a plain id

    def has_audio(self, note_id: str) -> bool:
        return any(audio_dir(note_id).glob("*.flac"))

    def delete_note(self, note_id: str) -> None:
        """Final: the store removes the content and leaves a tombstone, and
        the audio goes. The next sync tells the person's other devices."""
        self.store.delete_note(note_id)
        self.delete_audio(note_id)


def load_any_audio(path: Path) -> np.ndarray:
    """16 kHz mono float32 from any common audio file. soundfile reads wav,
    flac, aiff, ogg and mp3; everything else (m4a above all) goes through
    src/meetings/audio_decode.py, which raises an audio_decode.DecodeError
    (a RuntimeError) with a plain sentence when it cannot."""
    try:
        return audioproc.read_audio(path)
    except Exception:
        samples, rate = audio_decode.decode(path)
        return samples if rate == RATE else audioproc.resample(samples, rate)

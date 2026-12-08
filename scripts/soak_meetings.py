"""Meetings soak and fault matrix: try to lose or damage a meeting, with stand-ins.

Runs Waffler's real meetings engine (src/meetings: recorder, store, service,
retry loop) in child processes against stand-ins:

* audio sources that play synthetic tones carrying their own time: second k
  of a source is a 0.65 s tone at a frequency that names k, then 0.35 s of
  quiet ("Me" low, "Them" high), paced by the clock at --speed;
* a transcriber that reads the tones back ("me 017" from 0.4 s to 1.05 s of
  its audio), with faults on request: down, slow, rate-limited, 5xx, network
  drops, garbage, answers with no words (once, or for one chunk every time),
  one chunk refused;
* a notes writer that answers at once (or fails, or is slow).

Each scenario injects one fault: a kill -9 at a given stage (the child
SIGKILLs itself at that exact point, or this script kills it), a full disk
(and a memory ceiling, and a temporary folder that is full too), a database
that refuses writes or is damaged, a device that vanishes or sends zeros, a
device clock fast or slow, two sides that never pause together, a clock that
jumps, two presses at once, a service that fails.

The long meetings run the recorder's own clock as fast as the meeting
(`virtual_clock`): it keeps each source on the computer's clock, so that
clock must run at the meeting's pace for it to be measured. The others pace
the sources by the wall clock and scale the recorder's timings instead.
Then it checks the meeting as a person would, from the database itself:

  * every second said, up to the fault (less what the engine promises it may
    lose: the last few seconds after a kill), is in the transcript once, in
    order, at its own time, "Me" in step with "Them";
  * the meeting is finished (ready), with notes when there is a transcript;
  * what it says is true: "Waffler closed while this was recording" after a
    kill during the recording, no failure left once all is written down, a
    plain line for what could not be done.

    python scripts/soak_meetings.py [--quick] [--only NAME,...] [--list] [--keep] [--speed 5]

Exit code 0 when every scenario passed. Nothing real is touched: each
scenario has its own temporary data folder and home, no keys, no network, no
microphone and no provider. Only processes this script started are killed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
RATE = 16000
ME_HZ, THEM_HZ, STEP_HZ, CYCLE = 300.0, 2000.0, 12.5, 128   # 128 tones a side, then round again
TONE_S, GAP_S = 0.65, 0.35
SIDE_HZ = (ME_HZ + CYCLE * STEP_HZ + THEM_HZ) / 2          # between the two sides' tones


# ── the child: the engine, with stand-ins and one fault ────────────────────────


def _hard_kill(pid: int) -> None:
    """End a process at once, as kill -9 does: no cleanup, no flushing.
    Windows has no SIGKILL (seen on the Windows test machine 8 Dec 2026):
    there it is TerminateProcess."""
    if sys.platform != "win32":
        os.kill(pid, signal.SIGKILL)
        return
    import ctypes
    k32 = ctypes.windll.kernel32
    if pid == os.getpid():
        k32.TerminateProcess(k32.GetCurrentProcess(), 137)
        os._exit(137)
    handle = k32.OpenProcess(0x0001, False, pid)              # PROCESS_TERMINATE
    if not handle:
        raise ProcessLookupError(pid)
    try:
        if not k32.TerminateProcess(handle, 137):
            raise OSError(f"could not end process {pid}")
    finally:
        k32.CloseHandle(handle)


def _alive(pid: int) -> bool:
    """Is this process still running? On Windows os.kill(pid, 0) would END
    it (any signal but the two console events is TerminateProcess there), so
    it asks for the process's exit code instead."""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x1000, False, pid)              # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259   # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)

def _isolate(run: Path) -> None:
    """Before anything of Waffler's is imported: a data folder, meetings folder
    and home of this run's own, no keys, no keychain."""
    for sub in ("data", "home"):
        (run / sub).mkdir(parents=True, exist_ok=True)
    meetings = Path(os.environ.get("SOAK_MEETINGS_DIR") or run / "meetings")
    meetings.mkdir(parents=True, exist_ok=True)
    for k in list(os.environ):
        if k.endswith("_API_KEY") or k in ("NATTER_HOME",):
            os.environ.pop(k)
    os.environ.update(WAFFLER_DATA_DIR=str(run / "data"), WAFFLER_MEETINGS_HOME=str(meetings),
                      HOME=str(run / "home"), USERPROFILE=str(run / "home"), NATTER_NO_KEYRING="1",
                      WAFFLER_HELD_DIR=str(run / "held"))     # never the real temporary folder
    sys.path.insert(0, str(REPO / "src"))
    sys.path.insert(0, str(REPO))


def _tone_stream(start: int, n: int, base: float, ppm: float = 0.0, phase_s: float = 0.0):
    """Samples [start, start+n) of a side's endless tone stream. `phase_s`:
    the side's seconds begin this much later (its pauses fall elsewhere)."""
    import numpy as np
    idx = np.arange(start, start + n, dtype=np.int64)
    rate = RATE * (1.0 + ppm * 1e-6)                  # a device clock a little fast or slow
    t = idx / rate - phase_s
    k = np.floor(t).astype(np.int64)
    within = t - k
    freq = base + (k % CYCLE) * STEP_HZ
    on = (within < TONE_S) & (t >= 0)
    fade = np.clip(np.minimum(within, TONE_S - within) / 0.01, 0, 1)
    return (0.25 * np.sin(2 * np.pi * freq * within) * on * fade).astype(np.float32)


class _Control:
    """The fault switches, read from control.json (the parent can flip them)."""

    def __init__(self, run: Path):
        self.path = run / "control.json"
        self._cache, self._at = {}, 0.0

    def get(self, key, default=None):
        now = time.monotonic()
        if now - self._at > 0.1:
            try:
                self._cache = json.loads(self.path.read_text())
            except (OSError, ValueError):
                pass
            self._at = now
        return self._cache.get(key, default)


def _live_burner(audio, language):
    """Live words in the soak (--live): a window written down in as long as a
    quick decode takes on a processor (0.3 s of matrix work, the interpreter
    let go as the engine lets it go), answering with words."""
    import numpy as np
    a = np.full((256, 256), 0.5, dtype=np.float32)
    end = time.perf_counter() + 0.3
    while time.perf_counter() < end:
        a = np.tanh(a @ a.T * 1e-3)
    return [{"start": 0.0, "end": len(audio) / 16000, "text": "Words heard while it records, as a draft.",
             "avg_logprob": -0.2, "no_speech_prob": 0.02}]


def _child(run: Path, spec: dict) -> int:
    _isolate(run)
    import numpy as np
    from meetings import keys, llm, recorder as rec, service as service_mod, store as store_mod
    from meetings import transcribe as mt

    keys._memory = {}
    mt.uses_plus = lambda: False
    rec.uses_plus = lambda: False
    speed = float(spec.get("speed", 5.0))
    # The engine's own clocks scaled with the meeting's: at --speed 5 a tail is
    # still saved every 5 s of meeting, a source still stalls after 3 s of it.
    virtual = bool(spec.get("virtual_clock"))
    if virtual:
        # The recorder's clock runs as fast as the meeting: its timings stay
        # in seconds of meeting, and it can keep each source on that clock.
        import time as real_time

        class VClock:
            t0 = real_time.monotonic()
            jump = 0.0

            def monotonic(self):
                return 1_000_000.0 + (real_time.monotonic() - VClock.t0) * speed + VClock.jump

            def __getattr__(self, name):
                return getattr(real_time, name)
        rec.time = VClock()
        rec._TICK_S = 0.2 / speed
        rec.LIVE_REST_S = float(spec.get("live_rest_s", 60.0))
    else:
        rec._TICK_S = 0.2 / speed
        rec.TAIL_EVERY_S = 5.0 / speed
        rec.STALL_S = max(0.4, 3.0 / speed)
        rec.RESTART_AFTER_S = tuple(max(0.05, s / speed) for s in rec.RESTART_AFTER_S)
        rec.LOST_NOTICE_S = 5.0 / speed
        rec.LIVE_REST_S = float(spec.get("live_rest_s", 60.0)) / speed
        rec.SILENT_MIC_S = 20.0 / speed
    if spec.get("held_ceiling_mb"):
        os.environ["WAFFLER_HELD_CEILING_MB"] = str(spec["held_ceiling_mb"])
    control = _Control(run)
    status = {"pid": os.getpid(), "phase": "starting", "heard_s": 0.0, "warnings": [], "note": ""}
    T0 = {"t": None}

    def meeting_s() -> float:
        """Seconds of meeting so far: by the recorder's clock when it runs as
        fast as the meeting, else by the wall clock times the speed."""
        if virtual and T0.get("v") is not None:
            return rec.time.monotonic() - T0["v"]
        return (time.time() - T0["t"]) * speed if T0["t"] else 0.0

    def say(**kw):
        status.update(kw)
        tmp = run / "status.json.tmp"
        tmp.write_text(json.dumps(status))
        for attempt in range(100):
            try:
                tmp.replace(run / "status.json")
                break
            except PermissionError:      # Windows: the parent is reading it (8 Dec 2026)
                if attempt == 99:
                    raise
                time.sleep(0.01)

    def die():
        say(phase="dying")
        _hard_kill(os.getpid())

    die_at = spec.get("die") or {}
    counts: dict = {}

    def hit(stage: str) -> None:
        """Count a stage; SIGKILL this process at the n-th time it is reached."""
        counts[stage] = counts.get(stage, 0) + 1
        if die_at.get("at") == stage and counts[stage] == int(die_at.get("n", 1)):
            die()

    # ── stand-in sources ──
    class ToneSource(rec.Source):
        def __init__(self, name, base, ppm=0.0, phase_s=0.0):
            self.name, self.base, self.ppm, self.phase_s = name, base, ppm, phase_s
            self.pos = 0
            self.problem = ""
            self.opened = False

        def start(self):
            if control.get(f"refuse_open_{self.name}"):
                raise RuntimeError(control.get(f"refuse_open_{self.name}"))
            if control.get(f"slow_open_{self.name}"):
                time.sleep(float(control.get(f"slow_open_{self.name}")))
            # What was said while it was closed is never heard, as with a device.
            self.pos = int(self._now() * RATE * (1 + self.ppm * 1e-6)) if T0["t"] else 0
            self.opened = True

        def stop(self):
            self.opened = False

        def _now(self):
            if virtual and T0.get("v") is not None:
                return rec.time.monotonic() - T0["v"]        # the recorder's own clock, as a device's
            return (time.time() - T0["t"]) * speed if T0["t"] else 0.0

        def dead(self):
            return "unplugged" if control.get(f"unplug_{self.name}") else ""

        def restart(self):
            if control.get(f"unplug_{self.name}"):
                raise RuntimeError("no device")
            self.stop()
            self.start()
            return ""

        def pull(self):
            if not self.opened or control.get(f"unplug_{self.name}"):
                return np.zeros(0, dtype=np.float32)
            target = int(self._now() * RATE * (1 + self.ppm * 1e-6))
            n = max(0, target - self.pos)
            out = _tone_stream(self.pos, n, self.base, self.ppm, self.phase_s)
            self.pos = target
            if control.get(f"zeros_{self.name}"):
                out = np.zeros_like(out)
            return out

    sources_spec = spec.get("sources", ["mic"])

    def factory(settings):
        out = []
        for name in sources_spec:
            if name == "mic":
                out.append(ToneSource("mic", ME_HZ, float(spec.get("mic_ppm", 0.0))))
            elif name == "system":
                out.append(ToneSource("system", THEM_HZ, float(spec.get("system_ppm", 0.0)),
                                      float(spec.get("them_phase_s", 0.0))))
            elif name == "realmic":
                out.append(rec.MicSource())          # the real class, with a stand-in helper process
        return out

    # ── stand-in transcriber ──
    calls = {"n": 0}

    def decode(audio):
        """The tones in this audio, as lines."""
        w = int(RATE * 0.03)
        n = len(audio) // w
        if n == 0:
            return []
        rms = np.sqrt((audio[:n * w].reshape(n, w).astype(np.float64) ** 2).mean(axis=1))
        on = rms > 0.02
        out, i = [], 0
        while i < n:
            if not on[i]:
                i += 1
                continue
            j = i
            while j < n and on[j]:
                j += 1
            if j - i >= 8:                               # a burst of 0.24 s or more
                a, b = i * w, j * w
                seg = audio[a:b].astype(np.float64)
                spec_ = np.abs(np.fft.rfft(seg * np.hanning(len(seg)), 1 << 14))
                f = np.argmax(spec_) * RATE / (1 << 14)
                side, base = ("them", THEM_HZ) if f >= SIDE_HZ else ("me", ME_HZ)
                k = int(round((f - base) / STEP_HZ)) % CYCLE
                out.append({"start": a / RATE, "end": b / RATE, "text": f"{side} {k:03d}",
                            "avg_logprob": -0.1, "no_speech_prob": 0.01})
            i = j
        return out

    def backend(audio, provider, model, language):
        calls["n"] += 1
        if control.get("down"):
            time.sleep(0.02)
            raise TimeoutError("Request timed out.")
        hit("transcribe")
        if control.get("slow_s"):
            time.sleep(float(control.get("slow_s")))
        every = int(control.get("fail_every", 0) or 0)
        if every and calls["n"] % every == 0:
            kind = control.get("fail_kind", "server")
            if kind == "rate":
                e = RuntimeError("429 Too Many Requests")
                e.status_code = 429
            elif kind == "network":
                e = ConnectionError("connection reset by peer")
            else:
                e = RuntimeError("500 Internal Server Error")
                e.status_code = 500
            raise e
        lines = decode(audio)
        if control.get("empty_once") and not counts.get("empty_done") and lines:
            counts["empty_done"] = 1                   # someone spoke; no words came back, this once
            return []
        if control.get("empty_tone") and any(ln["text"] == control.get("empty_tone") for ln in lines):
            counts["empty"] = counts.get("empty", 0) + 1
            return []                                  # ... for this chunk, every time
        if control.get("garbage_once") and not counts.get("garbage_done"):
            counts["garbage_done"] = 1
            return [{"start": "soon", "end": None, "text": 12}]
        refuse = control.get("refuse_tone")
        if refuse and any(ln["text"] == refuse for ln in lines):
            e = RuntimeError("400 could not process the audio")
            e.status_code = 400
            raise e
        return lines

    def writer(system, messages):
        hit("notes")
        if control.get("notes_down"):
            e = RuntimeError("503 Service Unavailable")
            e.status_code = 503
            raise e
        if control.get("notes_slow_s"):
            time.sleep(float(control.get("notes_slow_s")))
        user = messages[-1]["content"]
        if "<transcript>" in user:
            return "TITLE: Soak meeting\n\n### What was said\n- Tones, in order."
        return "[]" if "label" in system.lower() else "OK"

    llm.resolve_provider = lambda settings=None: "custom"

    # ── faults in the engine's own steps (self-kill at an exact point) ──
    real_save = rec._save

    def save(path, audio):
        kind = "save-chunk" if path.name.endswith(".wait.flac") else \
            "save-tail" if path.name.endswith(".tail") else "save-other"
        if die_at.get("at") == kind and counts.get(kind, 0) + 1 == int(die_at.get("n", 1)):
            tmp = path.with_name(path.name + ".tmp")
            data = rec.audioproc.to_flac(audio)
            tmp.write_bytes(data[:len(data) // 2])           # half written, then the power goes
            die()
        hit(kind)
        return real_save(path, audio)
    rec._save = save

    real_audio_dir = rec.audio_dir

    def audio_dir(note_id):
        if control.get("disk_full"):
            raise OSError(28, "No space left on device")
        return real_audio_dir(note_id)
    rec.audio_dir = audio_dir
    real_held_dir = rec.held_dir

    def held_dir():
        if control.get("held_full"):                   # the temporary folder full too
            raise OSError(28, "No space left on device")
        return real_held_dir()
    rec.held_dir = held_dir

    real_written = rec._written

    def written(path, keep):
        hit("rename-written")
        return real_written(path, keep)
    rec._written = written

    real_add_chunk_lines = store_mod.Store.add_chunk_lines

    def add_chunk_lines(self, note_id, segments, chunks):
        if die_at.get("at") == "commit" and counts.get("commit", 0) + 1 == int(die_at.get("n", 1)):
            # Lines in, the record of them not yet committed: SQLite rolls back.
            with self._write:
                self.db.execute("BEGIN")
                self.add_segments(note_id, segments)
                die()
        hit("commit")
        return real_add_chunk_lines(self, note_id, segments, chunks)
    store_mod.Store.add_chunk_lines = add_chunk_lines

    real_end_session = store_mod.Store.end_session

    def end_session(self, *a, **k):
        hit("end-session")
        if control.get("db_locked_end") and counts.get("end-session") == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_end_session(self, *a, **k)
    store_mod.Store.end_session = end_session

    if spec.get("clock_jump"):
        import time as real_time

        class Clock:
            jump = 0.0

            def monotonic(self):
                return real_time.monotonic() + Clock.jump

            def __getattr__(self, name):
                return getattr(real_time, name)
        rec.time = Clock()

    # ── run ──
    mode = spec.get("mode", "record")
    # --live: live words on throughout (src/meetings/live.py), each window
    # written down by a stand-in as heavy as a quick decode on a processor.
    live_backend = _live_burner if os.environ.get("WAFFLER_SOAK_LIVE") == "1" else None
    svc = service_mod.Service(source_factory=factory, transcribe_backend=backend, llm_backend=writer,
                              live_backend=live_backend)
    if live_backend is not None:
        import threading

        def page():                       # the Meetings page, asking for them 4 times a second
            n = 0
            while True:
                try:
                    svc.live.state()
                    n += 1
                    if n % 8 == 0:        # what live words did, kept beside the scenario (--keep)
                        (run / "live.json").write_text(json.dumps(svc.live.stats))
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.25)
        threading.Thread(target=page, daemon=True, name="soak-page").start()
    if spec.get("settings"):
        svc.store.set_settings(spec["settings"])
    wall = {"s": 0.0}
    if spec.get("fake_wall"):
        from datetime import datetime, timedelta, timezone
        store_mod.now_iso = lambda: (datetime.now(timezone.utc) + timedelta(seconds=wall["s"])) \
            .isoformat(timespec="milliseconds")
        svc.clock = lambda: time.time() + wall["s"]
    svc.start_retry_loop(every_s=1.0)
    rss = []

    def heartbeat(extra=None):
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            peak = peak if sys.platform == "darwin" else peak * 1024
        except Exception:  # noqa: BLE001
            peak = 0
        st = svc.state()
        heard = meeting_s()
        if peak:
            rss.append((heard, peak))
        try:                                       # held audio in the temporary folder now, and at most
            held = len(list((run / "held").glob("*/*.flac"))) if (run / "held").exists() else 0
        except OSError:
            held = 0
        say(heard_s=heard, warnings=sorted(set(status["warnings"]) | set(st.get("warnings") or [])),
            recording=bool(st.get("recording")), rss=rss[-1][1] if rss else 0, held=held,
            held_peak=max(held, status.get("held_peak", 0)), **(extra or {}))

    def wait_done(timeout):
        end = time.time() + timeout
        while time.time() < end:
            rows = svc.store.db.execute("SELECT count(*) FROM notes WHERE status IN ('recording','processing') "
                                        "AND deleted=0").fetchone()[0]
            if not rows and not svc.recorder.busy_any() and not svc.recorder.unsaved() \
                    and not svc._enhancing:
                return True
            time.sleep(0.1)
        return False

    if mode == "recover":
        say(phase="recovering")
        wait_done(float(spec.get("timeout", 120)))
        svc.retry_due(everything=True)               # what a start does when the network is up
        ok = wait_done(float(spec.get("timeout", 120)))
        if spec.get("retry_all"):
            for _ in range(int(spec.get("retry_all"))):
                svc.retry_due(everything=True)
                wait_done(30)
        say(phase="done" if ok else "timeout")
        return 0 if ok else 3

    if mode == "retranscribe":
        nid = spec["note"]
        say(phase="retranscribing", note=nid)
        svc.retranscribe(nid)
        ok = wait_done(float(spec.get("timeout", 120)))
        say(phase="done" if ok else "timeout")
        return 0 if ok else 3

    note_id = spec.get("resume") or None
    (run / "t0.json").write_text(json.dumps({"t0": time.time(), "speed": speed}))
    if spec.get("two_starts"):
        import threading
        out = []

        def press():
            try:
                out.append(svc.start_recording(note_id)["id"])
            except Exception as e:  # noqa: BLE001
                out.append(f"error: {e}")
        T0["t"] = json.loads((run / "t0.json").read_text())["t0"]
        T0["v"] = rec.time.monotonic() if virtual else None
        ts = [threading.Thread(target=press) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        nid = next(o for o in out if not o.startswith("error"))
        say(two_starts=out)
    else:
        T0["t"] = json.loads((run / "t0.json").read_text())["t0"]
        T0["v"] = rec.time.monotonic() if virtual else None
        try:
            nid = svc.start_recording(note_id)["id"]
        except Exception as e:  # noqa: BLE001
            say(phase="start-failed", error=str(e))
            return 4
    say(phase="recording", note=nid, started_at=T0["t"])
    length = float(spec.get("length_s", 60.0))
    events = sorted(spec.get("events", []), key=lambda ev: ev["at"])
    while True:
        heard = meeting_s()
        while events and heard >= events[0]["at"]:
            ev = events.pop(0)
            if ev.get("set"):
                c = {}
                try:
                    c = json.loads(control.path.read_text())
                except (OSError, ValueError):
                    pass
                c.update(ev["set"])
                control.path.write_text(json.dumps(c))
            if ev.get("jump"):
                rec.time.__class__.jump += float(ev["jump"])        # the Clock or the VClock
            if ev.get("wall") is not None:
                wall["s"] += float(ev["wall"])
            if ev.get("replug"):
                svc.recorder.devices_changed()       # what the app's device monitor does (every 2 s)
        heartbeat()
        if heard >= length:
            break
        time.sleep(0.05)
    say(phase="stopping")
    how = spec.get("stop", "stop")
    if how == "shutdown":
        import meetings_ctl
        ctl = meetings_ctl.MeetingsController(log=lambda m: None)
        ctl._service = svc
        ctl.shutdown()
        say(phase="quit")
        os._exit(0)
    if spec.get("two_stops"):
        import threading
        ts = [threading.Thread(target=svc.stop_recording) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
    else:
        svc.stop_recording()
    for ev in spec.get("after_stop", []):
        time.sleep(float(ev.get("wait", 0)) / speed)
        end = time.time() + 60
        while time.time() < end and (svc.recorder._finishing or svc.recorder.state()["pending_chunks"]
                                     or svc.store.db.execute("SELECT count(*) FROM notes WHERE "
                                                             "status='processing'").fetchone()[0]):
            time.sleep(0.05)
        c = json.loads(control.path.read_text()) if control.path.exists() else {}
        c.update(ev["set"])
        control.path.write_text(json.dumps(c))
        if ev.get("flush"):
            svc.recorder.flush_unsaved()
        if ev.get("retry"):
            svc.retry_due(everything=True)
    heartbeat({"phase": "finishing"})
    ok = wait_done(float(spec.get("timeout", 120)))
    heartbeat({"phase": "done" if ok else "timeout", "peak_rss": max((r for _, r in rss), default=0),
               "rss_early": next((r for h, r in rss if h >= min(600.0, length / 4)), 0)})
    return 0 if ok else 3


# ── the parent: scenarios, checks and the table ────────────────────────────────

@dataclass
class Result:
    name: str
    area: str
    ok: bool
    detail: str
    seconds: float = 0.0


@dataclass
class Run:
    dir: Path
    speed: float
    meetings: Path = field(init=False)

    def __post_init__(self):
        self.meetings = self.dir / "meetings"

    def control(self, **values):
        path = self.dir / "control.json"
        c = json.loads(path.read_text()) if path.exists() else {}
        c.update(values)
        path.write_text(json.dumps(c))

    def status(self) -> dict:
        try:
            return json.loads((self.dir / "status.json").read_text())
        except (OSError, ValueError):
            return {}

    def child(self, spec: dict, wait: bool = True, timeout: float = 300.0, env: dict | None = None):
        spec = {"speed": self.speed, **spec}
        log = open(self.dir / "child.log", "a")
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--child", str(self.dir),
                                 json.dumps(spec)], stdout=log, stderr=subprocess.STDOUT,
                                env={**os.environ, **(env or {})})
        if not wait:
            return proc
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return "timeout"

    def wait_for(self, pred, timeout=60.0):
        end = time.time() + timeout
        while time.time() < end:
            st = self.status()
            if pred(st):
                return st
            time.sleep(0.05)
        return None

    def db(self):
        con = sqlite3.connect(self.meetings / "meetings.db")
        con.row_factory = sqlite3.Row
        return con

    def note(self, note_id: str = "") -> dict:
        with self.db() as con:
            row = con.execute("SELECT * FROM notes WHERE deleted=0 " + ("AND id=?" if note_id else
                              "ORDER BY created_at DESC LIMIT 1"), (note_id,) if note_id else ()).fetchone()
            return dict(row) if row else {}

    def lines(self, note_id: str) -> list[dict]:
        with self.db() as con:
            return [dict(r) for r in con.execute(
                "SELECT source, session_n, start_s, end_s, text FROM segments WHERE note_id=? ORDER BY start_s",
                (note_id,))]


def coverage(lines: list[dict], side: str, upto_s: float, offset_hint: float = 0.0) -> dict:
    """How the tones of one side came through: which seconds are missing
    below `upto_s`, which are there twice, which sit in the wrong place."""
    mine = [ln for ln in lines if ln["text"].startswith(side + " ")]
    if not mine:
        return {"n": 0, "missing": list(range(int(upto_s))), "twice": [], "misplaced": [], "offset": 0.0,
                "last": -1}
    seconds = {}
    misplaced, twice = [], []
    # The side's own offset on the meeting's clock (when it opened), small
    # against a round of tones: the median, each taken round the cycle.
    offs = sorted((ln["start_s"] - int(ln["text"].split()[1]) + CYCLE / 2) % CYCLE - CYCLE / 2 for ln in mine)
    base = offs[len(offs) // 2]
    for ln in mine:
        k = int(ln["text"].split()[1])
        # Which second this is: the one of this tone nearest where it sits.
        guess = ln["start_s"] - base
        j = int(round((guess - k) / CYCLE)) * CYCLE + k
        if abs(ln["start_s"] - (j + base)) > 1.0:
            misplaced.append(round(ln["start_s"], 1))
        if j in seconds:
            twice.append(j)
        seconds[j] = ln
    first = min(seconds)
    missing = [j for j in range(max(0, first), int(upto_s)) if j not in seconds]
    return {"n": len(seconds), "missing": missing, "twice": twice, "misplaced": misplaced,
            "offset": base, "last": max(seconds), "first": first,
            "starts": {j: ln["start_s"] for j, ln in seconds.items()}}


def _brief(items, n=6) -> str:
    items = list(items)
    return (", ".join(map(str, items[:n])) + (f" (+{len(items) - n})" if len(items) > n else "")) if items else "none"


def check_meeting(run: Run, note_id: str, upto_s: float, sides=("me",), *, error_starts: str | None = "",
                  need_notes: bool = True, max_missing: int = 0, allow_gap: tuple | None = None) -> tuple[bool, str]:
    note = run.note(note_id)
    if not note:
        return False, "the meeting is gone"
    lines = run.lines(note_id)
    problems, facts = [], []
    if note["status"] != "ready":
        problems.append(f"status {note['status']}")
    for side in sides:
        c = coverage(lines, side, upto_s)
        missing = [j for j in c["missing"] if not (allow_gap and allow_gap[0] <= j < allow_gap[1])]
        facts.append(f"{side}: {c['n']} s")
        if len(missing) > max_missing:
            problems.append(f"{side} missing {len(missing)} s: {_brief(missing)}")
        if c["twice"]:
            problems.append(f"{side} twice: {_brief(c['twice'])}")
        if c["misplaced"]:
            problems.append(f"{side} misplaced at {_brief(c['misplaced'])}")
    if error_starts is not None:
        if error_starts == "" and note["error"]:
            problems.append(f"error {note['error']!r}")
        elif error_starts and not note["error"].startswith(error_starts):
            problems.append(f"error {note['error']!r}, wanted {error_starts!r}...")
    if need_notes and lines and not note["summary"].strip():
        problems.append("no notes")
    waiting = list((run.meetings / "audio" / note_id).glob("*.wait.flac")) if (run.meetings / "audio" / note_id).exists() else []
    if waiting and error_starts == "":
        problems.append(f"{len(waiting)} chunks still waiting")
    return (not problems), "; ".join(problems) if problems else ", ".join(facts) + \
        (f"; says {note['error'][:60]!r}" if note["error"] else "")


# What a kill may lose: the audio since the last tail (TAIL_EVERY_S of the
# meeting), one tick of it, and a second of slack for where a tone falls.
KILL_LOSS_S = 5.0 + 1.0 + 1.5


def _kill_recording(run: Run, at_s: float, sides=("mic",)) -> tuple[bool, str]:
    proc = run.child({"length_s": at_s + 3600, "sources": list(sides)}, wait=False)
    st = run.wait_for(lambda s: s.get("phase") == "recording" and s.get("heard_s", 0) >= at_s, timeout=at_s / run.speed + 30)
    if not st:
        proc.kill()
        return False, "never reached the kill point"
    _hard_kill(proc.pid)
    proc.wait()
    heard = run.status()["heard_s"]
    on_disk = len(list((run.meetings / "audio").glob("*/s*_*")))
    code = run.child({"mode": "recover"})
    note = run.note(st["note"])
    names = tuple("me" if s == "mic" else "them" for s in sides)
    ok, detail = check_meeting(run, st["note"], heard - KILL_LOSS_S, names,
                               error_starts="Waffler closed while this was recording")
    return ok and code == 0, f"killed at {heard:.0f} s, {on_disk} files on disk; " + detail + \
        ("" if code == 0 else f"; recovery exit {code}") + ("" if note else "")


def _die_at(run: Run, stage: str, n: int, *, length=120.0, extra=None, cut_short=True,
            recover_extra=None) -> tuple[bool, str]:
    spec = {"length_s": length, "die": {"at": stage, "n": n}, **(extra or {})}
    code = run.child(spec)
    st = run.status()
    if st.get("phase") != "dying":
        return False, f"never reached {stage} #{n} (phase {st.get('phase')}, exit {code})"
    heard = st.get("heard_s", 0)
    code = run.child({"mode": "recover", **(recover_extra or {})})
    upto = (heard - KILL_LOSS_S) if cut_short else length - 1
    ok, detail = check_meeting(run, st["note"], upto, error_starts=(
        "Waffler closed while this was recording" if cut_short else ""))
    return ok and code == 0, f"died at {stage} #{n} ({heard:.0f} s heard); " + detail


# ── scenarios ──────────────────────────────────────────────────────────────────

def s_clean(run: Run):
    code = run.child({"length_s": 180, "sources": ["mic", "system"]})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 180 - 1, ("me", "them"))
    return ok and code == 0 and not st.get("warnings"), detail + (f"; warnings {st.get('warnings')}" if st.get("warnings") else "")


def s_kill_early(run: Run):
    return _kill_recording(run, 37.0)


def s_kill_late(run: Run):
    return _kill_recording(run, 233.0, sides=("mic", "system"))


def s_kill_chunk_save(run: Run):
    return _die_at(run, "save-chunk", 3)


def s_kill_tail_save(run: Run):
    return _die_at(run, "save-tail", 9)


def s_kill_stop(run: Run):
    return _die_at(run, "end-session", 1, length=75.0)


def s_kill_live_transcribe(run: Run):
    return _die_at(run, "transcribe", 3)


def s_kill_commit(run: Run):
    return _die_at(run, "commit", 2)


def s_kill_rename(run: Run):
    return _die_at(run, "rename-written", 2)


def s_kill_finishing(run: Run):
    """All chunks wait (the service down during the meeting); killed while
    they are written down after Stop."""
    spec = {"length_s": 100, "events": [{"at": 0, "set": {"down": True}}],
            "after_stop": [{"wait": 0, "set": {"down": False}, "retry": True}],
            "die": {"at": "transcribe", "n": 3}, "live_rest_s": 6000}
    code = run.child(spec)
    st = run.status()
    if st.get("phase") != "dying":
        return False, f"never died while finishing (phase {st.get('phase')}, exit {code})"
    run.control(down=False)
    code = run.child({"mode": "recover"})
    ok, detail = check_meeting(run, st["note"], 100 - 1)
    return ok and code == 0, detail


def s_kill_notes(run: Run):
    return _die_at(run, "notes", 1, length=60.0, cut_short=False)


def s_kill_twice(run: Run):
    """Killed while recording, then killed again while the next start
    finishes it, then started a third time."""
    proc = run.child({"length_s": 9999}, wait=False)
    st = run.wait_for(lambda s: s.get("phase") == "recording" and s.get("heard_s", 0) >= 90, timeout=60)
    _hard_kill(proc.pid)
    proc.wait()
    heard = run.status()["heard_s"]
    run.child({"mode": "recover", "die": {"at": "transcribe", "n": 1}})    # the tail, or the last chunk
    second = run.status().get("phase")
    code = run.child({"mode": "recover"})
    ok, detail = check_meeting(run, st["note"], heard - KILL_LOSS_S,
                               error_starts="Waffler closed while this was recording")
    return ok and code == 0 and second == "dying", f"second start died: {second == 'dying'}; " + detail


def s_kill_retranscribe(run: Run):
    """A meeting recorded in two parts (resumed); Transcribe again killed
    half way; the next start writes every part down again."""
    run.child({"length_s": 60})
    nid = run.status()["note"]
    run.child({"length_s": 60, "resume": nid})
    before = len(run.lines(nid))
    run.child({"mode": "retranscribe", "note": nid, "die": {"at": "commit", "n": 3}})
    died = run.status().get("phase") == "dying"
    code = run.child({"mode": "recover"})
    lines = run.lines(nid)
    sessions = sorted({ln["session_n"] for ln in lines})
    texts = [(ln["session_n"], ln["text"]) for ln in lines]
    ok = died and code == 0 and sessions == [1, 2] and len(texts) == len(set(texts)) and len(lines) >= before - 2
    return ok, f"died: {died}; {before} lines before, {len(lines)} after, recordings {sessions}"


def s_kill_mic_helper(run: Run):
    """The real MicSource with a stand-in helper process; the helper is
    killed (kill -9) mid-meeting and must be started again."""
    helper = run.dir / "mic_helper.py"
    helper.write_text(MIC_HELPER)
    env = {"MEETINGS_MIC_COMMAND": f"'{sys.executable}' '{helper}' '{run.dir}'"}
    spec = {"length_s": 80, "real_mic": True}
    proc = run.child({**spec, "sources": ["realmic"]}, wait=False, env=env)
    st = run.wait_for(lambda s: s.get("phase") == "recording" and s.get("heard_s", 0) >= 30, timeout=40)
    pidfile = run.dir / "helper.pid"
    end = time.time() + 10
    while not pidfile.exists() and time.time() < end:
        time.sleep(0.05)
    if not st or not pidfile.exists():
        proc.kill()
        return False, "the helper never started"
    first = int(pidfile.read_text())
    _hard_kill(first)
    code = proc.wait(timeout=120)
    second = int(pidfile.read_text()) if pidfile.exists() else first
    note = run.note(st["note"])
    lines = run.lines(st["note"])
    after = [ln for ln in lines if ln["start_s"] > 40]
    ok = code == 0 and second != first and note["status"] == "ready" and len(after) >= 20
    return ok, f"helper {first} killed, {'restarted as ' + str(second) if second != first else 'not restarted'}; " \
               f"{len(lines)} lines, {len(after)} after the kill; warnings {run.status().get('warnings')}"


def s_kill_app_leaves_no_helper(run: Run):
    """kill -9 of Waffler itself: its microphone helper notices its stdin
    close and exits, rather than holding the microphone for ever."""
    helper = run.dir / "mic_helper.py"
    helper.write_text(MIC_HELPER)
    env = {"MEETINGS_MIC_COMMAND": f"'{sys.executable}' '{helper}' '{run.dir}'"}
    proc = run.child({"length_s": 9999, "sources": ["realmic"]}, wait=False, env=env)
    st = run.wait_for(lambda s: s.get("phase") == "recording" and s.get("heard_s", 0) >= 20, timeout=40)
    pidfile = run.dir / "helper.pid"
    if not st or not pidfile.exists():
        proc.kill()
        return False, "the helper never started"
    pid = int(pidfile.read_text())
    _hard_kill(proc.pid)
    proc.wait()
    end = time.time() + 5
    alive = True
    while time.time() < end and alive:
        if _alive(pid):
            time.sleep(0.05)
        else:
            alive = False
    if alive:
        _hard_kill(pid)               # ours: started by this run's child
    code = run.child({"mode": "recover"})
    ok, detail = check_meeting(run, st["note"], 20 - KILL_LOSS_S,
                               error_starts="Waffler closed while this was recording")
    return ok and code == 0 and not alive, f"helper {'still running' if alive else 'gone'} after the kill; " + detail


def s_quit(run: Run):
    code = run.child({"length_s": 70, "stop": "shutdown"})
    st = run.status()
    again = run.child({"mode": "recover"})
    ok, detail = check_meeting(run, st["note"], 70 - 2)
    return ok and code == 0 and again == 0, detail + ("" if again == 0 else f"; next start exit {again}")


# Me and Them in step: each side is kept within 20 ms of the computer's clock
# (recorder._Drift), and a tone line is placed in steps of 30 ms.
IN_STEP_S = 0.1


def s_long(run: Run, hours: float, mic_ppm: float = 100.0, system_ppm: float = 0.0, them_phase_s: float = 0.0):
    """A long meeting, both sources, the recorder's clock as fast as the
    meeting. Every second of each side once, at its own time; Me in step
    with Them from start to end, whatever the devices' clocks (a microphone
    100 ppm fast was 1.08 s after Them at 3 h before the clock keeping);
    no word heard twice where a chunk was cut (105 before each source was
    cut at its own pause); memory flat."""
    length = hours * 3600
    code = run.child({"length_s": length, "sources": ["mic", "system"], "mic_ppm": mic_ppm,
                      "system_ppm": system_ppm, "them_phase_s": them_phase_s, "virtual_clock": True,
                      "speed": max(run.speed, 60.0), "timeout": 900,
                      "settings": {"split_call_voices": False}}, timeout=length / 60 + 1200)
    st = run.status()
    note = run.note(st.get("note", ""))
    lines = run.lines(st.get("note", ""))
    me = coverage(lines, "me", length - 2)
    them = coverage(lines, "them", length - 2)
    files = list((run.meetings / "audio" / st.get("note", "x")).glob("*.flac"))
    size = sum(f.stat().st_size for f in files)
    drift = abs((me.get("offset", 0) or 0) - (them.get("offset", 0) or 0) - them_phase_s)
    # Me against Them for the same second said, over the last two minutes.
    both = [me["starts"][j] - them["starts"][j] + them_phase_s for j in me.get("starts", {})
            if j in them.get("starts", {}) and j > length - 120]
    end_skew = sorted(both)[len(both) // 2] if both else 0.0
    growth = (st.get("peak_rss", 0) - st.get("rss_early", 0)) / 1e6
    # A second heard twice whose tone a chunk cut runs through is a word
    # split by the cut (counted, as before each source had its own cuts);
    # every second heard twice is a failure now.
    cuts = sorted({int(f.name.split("_")[1]) / 1000 for f in files})
    import bisect

    def split(side, j):
        rows = [ln for ln in lines if ln["text"].startswith(side + " ") and abs(ln["start_s"] - j) < 3]
        for a in rows:
            i = bisect.bisect_left(cuts, a["start_s"] - 1.0)
            if any(a["start_s"] - 1.0 <= c <= a["end_s"] + 1.0 for c in cuts[i:i + 3]):
                return True
        return False
    splits = {name: [j for j in c["twice"] if split(name, j)] for name, c in (("me", me), ("them", them))}
    problems = []
    if code != 0 or note.get("status") != "ready":
        problems.append(f"exit {code}, status {note.get('status')}")
    for name, c in (("me", me), ("them", them)):
        if len(c["missing"]) > 3 or c["twice"]:
            problems.append(f"{name} missing {len(c['missing'])}: {_brief(c['missing'])}, twice {_brief(c['twice'])}")
    if abs(end_skew) > IN_STEP_S or drift > IN_STEP_S:
        problems.append(f"Me and Them out of step: {end_skew:+.2f} s at the end, {drift:.2f} s on the whole")
    if growth > 300:
        problems.append(f"memory grew {growth:.0f} MB")
    return not problems, ("; ".join(problems) + "; " if problems else "") + \
        f"{len(lines)} lines, {len(files)} chunk files {size / 1e6:.0f} MB, peak RSS {st.get('peak_rss', 0) / 1e6:.0f} MB " \
        f"(+{growth:.0f} MB after the first quarter), Me/Them start offset {drift:.2f} s, Me after Them at the end {end_skew:+.2f} s, " \
        f"words split by a cut and heard twice: Me {len(splits['me'])}, Them {len(splits['them'])}"


def s_never_pause_together(run: Run):
    """Them's pauses never fall in Me's (their seconds half a second apart):
    every cut finds one of them speaking. No word is split or lost."""
    code = run.child({"length_s": 1200, "sources": ["mic", "system"], "them_phase_s": 0.5,
                      "virtual_clock": True, "speed": 30.0, "timeout": 300,
                      "settings": {"split_call_voices": False}}, timeout=600)
    st = run.status()
    note = run.note(st.get("note", ""))
    lines = run.lines(st.get("note", ""))
    problems = []
    for side, phase in (("me", 0.0), ("them", 0.5)):
        c = coverage(lines, side, 1200 - 2)
        if c["twice"] or len(c["missing"]) > 2:
            problems.append(f"{side} twice {_brief(c['twice'])}, missing {_brief(c['missing'])}")
    if code != 0 or note.get("status") != "ready":
        problems.append(f"exit {code}, status {note.get('status')}")
    return not problems, "; ".join(problems) or f"{len(lines)} lines, every second of each side once"


def s_empty_once(run: Run):
    """The first answer comes back with no words for a chunk with speech:
    asked again (the other provider), nothing missing, nothing said wrong."""
    run.control(empty_once=True)
    code = run.child({"length_s": 90})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 89)
    return ok and code == 0, detail


def s_empty_chunk(run: Run):
    """One chunk comes back with no words every time: tried again, then set
    aside like a refused chunk, with a line saying which stretch couldn't
    be transcribed; the rest of the meeting is all there."""
    run.control(empty_tone="me 040")
    code = run.child({"length_s": 120, "after_stop": [{"wait": 1, "set": {}, "retry": True}] * 4,
                      "timeout": 60})
    st = run.status()
    lines = run.lines(st["note"])
    missing = [ln["text"] for ln in lines if "couldn't be transcribed" in ln["text"]]
    c = coverage(lines, "me", 119)
    note = run.note(st["note"])
    ok = code == 0 and len(missing) == 1 and len(c["missing"]) <= 30 and not c["twice"] and note["status"] == "ready"
    return ok, f"lines say {missing}; me missing {len(c['missing'])} s ({_brief(c['missing'], 3)})"


def _held_files(run: Run) -> list:
    return sorted((run.dir / "held").glob("*/*.flac")) if (run.dir / "held").exists() else []


def s_disk_full_spills(run: Run):
    """The disk full for 15 minutes with a memory ceiling of 2 MB (a minute
    of one source): the oldest held audio goes to the temporary folder and
    the person is told; when there is room it all goes to its meeting."""
    code = run.child({"length_s": 1000, "speed": 20.0, "held_ceiling_mb": 2, "timeout": 300,
                      "events": [{"at": 30, "set": {"disk_full": True}},
                                 {"at": 930, "set": {"disk_full": False}}]}, timeout=600)
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 999)
    told = any("temporary folder" in w for w in st.get("warnings", []))
    left = _held_files(run)
    return ok and code == 0 and told and not left and st.get("held_peak", 0) > 0, \
        detail + f"; told: {told}; {st.get('held_peak', 0)} chunks went to the temporary folder, {len(left)} left there; " \
        f"peak RSS {st.get('peak_rss', 0) / 1e6:.0f} MB"


def s_disk_full_spill_then_kill(run: Run):
    """The disk full, the oldest held audio in the temporary folder, then
    kill -9: what was in memory is gone (nothing can keep it), but what went
    to the temporary folder is found on the next start, in its place."""
    proc = run.child({"length_s": 9999, "speed": 20.0, "held_ceiling_mb": 2,
                      "events": [{"at": 30, "set": {"disk_full": True}}]}, wait=False)
    st = run.wait_for(lambda s: s.get("heard_s", 0) >= 400, timeout=120)
    if not st:
        proc.kill()
        return False, "never reached the kill point"
    _hard_kill(proc.pid)
    proc.wait()
    spilled = len(_held_files(run))
    run.control(disk_full=False)
    code = run.child({"mode": "recover"})
    note = run.note(st["note"])
    c = coverage(run.lines(st["note"]), "me", 400)
    kept_upto = max([j for j in range(0, 400) if all(k not in c["missing"] for k in range(1, j))] or [0])
    # 2 MB in memory is about 62 s of one source: lost with the process.
    ok = code == 0 and note["status"] == "ready" and not c["twice"] and spilled > 0 and kept_upto >= 400 - 62 - 30 \
        and note["error"].startswith("Waffler closed while this was recording") and not _held_files(run)
    return ok, f"{spilled} chunks in the temporary folder at the kill; every second kept up to {kept_upto} s of 400 s; " \
               f"twice {_brief(c['twice'])}; says {note['error'][:60]!r}"


def s_disk_full_nowhere(run: Run):
    """The disk full and the temporary folder full too: the held audio stays
    in memory past the ceiling, nothing is dropped, and the person is told."""
    code = run.child({"length_s": 330, "speed": 20.0, "held_ceiling_mb": 1, "timeout": 300,
                      "events": [{"at": 30, "set": {"disk_full": True, "held_full": True}},
                                 {"at": 300, "set": {"disk_full": False, "held_full": False}}]}, timeout=600)
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 329)
    told = any("memory" in w.lower() for w in st.get("warnings", []))
    return ok and code == 0 and told, detail + f"; told: {told}; peak RSS {st.get('peak_rss', 0) / 1e6:.0f} MB"


def s_mic_unplugged(run: Run):
    code = run.child({"length_s": 120, "sources": ["mic", "system"],
                      "events": [{"at": 40, "set": {"unplug_mic": True}},
                                 {"at": 70, "set": {"unplug_mic": False}},
                                 {"at": 72, "replug": True}]})          # the device monitor's next poll
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 119, ("me", "them"), allow_gap=(39, 74))
    told = any("Microphone" in w for w in st.get("warnings", []))
    return ok and code == 0 and told, detail + f"; told: {told}"


def s_mic_fails_to_open(run: Run):
    run.control(refuse_open_mic="The microphone took too long to open for the meeting.")
    code = run.child({"length_s": 120, "sources": ["mic", "system"],
                      "events": [{"at": 20, "set": {"refuse_open_mic": ""}}]})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 119, ("me", "them"), allow_gap=(0, 30))
    return ok and code == 0, detail


def s_both_fail(run: Run):
    run.control(refuse_open_mic="no microphone", refuse_open_system="permission: allow Waffler")
    code = run.child({"length_s": 10, "sources": ["mic", "system"]})
    st = run.status()
    notes = run.db().execute("SELECT count(*) FROM notes WHERE deleted=0").fetchone()[0]
    ok = code == 4 and st.get("phase") == "start-failed" and "No audio input" in st.get("error", "") and notes == 0
    return ok, f"start said {st.get('error')!r}, {notes} notes left"


def s_mic_zeros(run: Run):
    run.control(zeros_mic=True)
    code = run.child({"length_s": 90, "sources": ["mic"]})
    st = run.status()
    note = run.note(st["note"])
    said = any("no sound" in w for w in st.get("warnings", []))
    ok = code == 0 and said and note["error"].startswith("No speech was heard")
    return ok, f"during: {said}; after: {note['error'][:60]!r}"


def s_system_silent(run: Run):
    run.control(zeros_system=True)
    code = run.child({"length_s": 90, "sources": ["mic", "system"]})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 89, ("me",))
    return ok and code == 0 and not st.get("warnings"), detail + f"; warnings {st.get('warnings')}"


def s_disk_full_while_recording(run: Run):
    code = run.child({"length_s": 150, "events": [{"at": 30, "set": {"disk_full": True}},
                                                  {"at": 90, "set": {"disk_full": False}}]})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 149)
    told = any("free space" in w for w in st.get("warnings", []))
    return ok and code == 0 and told, detail + f"; told: {told}"


def s_disk_full_and_service_down(run: Run):
    spec = {"length_s": 90, "events": [{"at": 20, "set": {"disk_full": True, "down": True}}],
            "after_stop": [{"wait": 5, "set": {"probe": 1}},
                           {"wait": 5, "set": {"disk_full": False, "down": False}, "flush": True, "retry": True}]}
    code = run.child(spec)
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 89)
    return ok and code == 0, detail


def s_disk_full_then_kill(run: Run):
    """The disk full and then the power goes: what was held in memory is
    lost (nothing can save it), but the meeting says where it stops and
    keeps everything that reached the disk, the tails included."""
    proc = run.child({"length_s": 9999, "events": [{"at": 40, "set": {"disk_full": True}}]}, wait=False)
    st = run.wait_for(lambda s: s.get("heard_s", 0) >= 80, timeout=60)
    _hard_kill(proc.pid)
    proc.wait()
    run.control(disk_full=False)
    code = run.child({"mode": "recover"})
    note = run.note(st["note"])
    c = coverage(run.lines(st["note"]), "me", 40 - KILL_LOSS_S)
    ok = code == 0 and note["status"] == "ready" and not c["missing"] and not c["twice"] and \
        note["error"].startswith("Waffler closed while this was recording")
    return ok, f"kept up to {c['last']} s of 80 s (disk full from 40 s); says {note['error'][:70]!r}"


def s_db_locked_at_stop(run: Run):
    run.control(db_locked_end=True)
    code = run.child({"length_s": 60})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 59)
    return ok and code == 0, detail


def s_db_damaged(run: Run):
    (run.meetings).mkdir(parents=True, exist_ok=True)
    (run.meetings / "meetings.db").write_bytes(b"SQLite format 3\x00" + b"\x13" * 4000)
    code = run.child({"length_s": 40})
    st = run.status()
    ok, detail = check_meeting(run, st.get("note", ""), 39)
    kept = [p.name for p in run.meetings.iterdir() if ".damaged-" in p.name]
    told = any("damaged" in w for w in st.get("warnings", []))
    return ok and code == 0 and kept and told, detail + f"; kept {kept}; told: {told}"


def s_corrupt_chunk(run: Run):
    """A waiting chunk that cannot be read: the rest is written down and the
    stretch is named as missing."""
    spec = {"length_s": 100, "events": [{"at": 0, "set": {"down": True}}], "live_rest_s": 6000}
    run.child({**spec, "stop": "stop", "timeout": 5})
    nid = run.status()["note"]
    waits = sorted((run.meetings / "audio" / nid).glob("*.wait.flac"))
    if not waits:
        return False, "nothing waited"
    waits[1].write_bytes(b"fLaC" + os.urandom(2000))
    run.control(down=False)
    code = run.child({"mode": "recover", "retry_all": 4})
    lines = run.lines(nid)
    missing = [ln["text"] for ln in lines if "couldn't be transcribed" in ln["text"]]
    c = coverage(lines, "me", 99)
    ok = code == 0 and len(missing) == 1 and len(c["missing"]) <= 30 and not c["twice"]
    return ok, f"{len(waits)} waited, one damaged: lines say {missing}; me missing {len(c['missing'])} s"


def s_odd_path(run: Run):
    odd = run.dir / "Zoë's \"meetings\" 📝 (copy) ñ"
    code = run.child({"length_s": 60}, env={"SOAK_MEETINGS_DIR": str(odd)})
    st = run.status()
    run.meetings = odd
    ok, detail = check_meeting(run, st["note"], 59)
    return ok and code == 0, detail


def s_sleep(run: Run):
    code = run.child({"length_s": 80, "sources": ["mic"], "clock_jump": True,
                      "events": [{"at": 30, "jump": 12 * 3600, "set": {"unplug_mic": True}},
                                 {"at": 31, "set": {"unplug_mic": False}}]})
    st = run.status()
    note = run.note(st["note"])
    said = any("asleep" in w for w in st.get("warnings", []))
    big = st.get("peak_rss", 0) / 1e6
    ok = code == 0 and note["status"] == "ready" and said and big < 1500
    return ok, f"peak RSS {big:.0f} MB; told: {said}; length {note['duration_s']:.0f} s"


def s_wall_clock_jumps(run: Run):
    """The wall clock moved an hour back and then a day forward while
    recording (the recorder keeps its time by the monotonic clock)."""
    code = run.child({"length_s": 90, "fake_wall": True,
                      "events": [{"at": 30, "wall": -3600}, {"at": 60, "wall": 86400 + 3600}]})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 89)
    return ok and code == 0, detail


def s_two_starts(run: Run):
    code = run.child({"length_s": 40, "two_starts": True})
    st = run.status()
    with run.db() as con:
        notes = con.execute("SELECT count(*) FROM notes WHERE deleted=0").fetchone()[0]
    ok, detail = check_meeting(run, st["note"], 39)
    return ok and code == 0 and notes == 1, f"{notes} notes, starts said {st.get('two_starts')}; " + detail


def s_two_stops(run: Run):
    code = run.child({"length_s": 60, "two_stops": True})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 59)
    return ok and code == 0, detail


def s_service_down(run: Run):
    spec = {"length_s": 120, "events": [{"at": 10, "set": {"down": True}}],
            "after_stop": [{"wait": 2, "set": {"down": False}, "retry": True}]}
    code = run.child(spec)
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 119)
    return ok and code == 0, detail


def _flaky(run: Run, kind: str, every: int):
    run.control(fail_every=every, fail_kind=kind)
    code = run.child({"length_s": 120, "after_stop": [{"wait": 1, "set": {"fail_every": 0}, "retry": True}]})
    st = run.status()
    return check_meeting(run, st["note"], 119)[0] and code == 0, check_meeting(run, st["note"], 119)[1]


def s_rate_limited(run: Run):
    return _flaky(run, "rate", 2)


def s_server_errors(run: Run):
    return _flaky(run, "server", 3)


def s_network_drops(run: Run):
    return _flaky(run, "network", 2)


def s_garbage(run: Run):
    run.control(garbage_once=True)
    code = run.child({"length_s": 90, "after_stop": [{"wait": 1, "set": {}, "retry": True}]})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 89)
    return ok and code == 0, detail


def s_refused_chunk(run: Run):
    run.control(refuse_tone="me 040")
    code = run.child({"length_s": 120, "after_stop": [{"wait": 1, "set": {}, "retry": True}] * 4,
                      "timeout": 60})
    st = run.status()
    lines = run.lines(st["note"])
    missing = [ln["text"] for ln in lines if "couldn't be transcribed" in ln["text"]]
    c = coverage(lines, "me", 119)
    ok = code == 0 and len(missing) == 1 and len(c["missing"]) <= 30 and not c["twice"]
    return ok, f"lines say {missing}; me missing {len(c['missing'])} s ({_brief(c['missing'], 3)})"


def s_slow_service(run: Run):
    run.control(slow_s=6.0)                 # slower than chunks arrive: they queue up
    code = run.child({"length_s": 150, "timeout": 300})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 149)
    return ok and code == 0, detail


def s_notes_down(run: Run):
    run.control(notes_down=True)
    code = run.child({"length_s": 60, "after_stop": [{"wait": 1, "set": {"notes_down": False}, "retry": True}]})
    st = run.status()
    ok, detail = check_meeting(run, st["note"], 59)
    return ok and code == 0, detail


MIC_HELPER = r'''
import json, os, sys, time
import numpy as np
run = sys.argv[1]
open(os.path.join(run, "helper.pid"), "w").write(str(os.getpid()))
c = json.load(open(os.path.join(run, "t0.json")))
t0, speed = c["t0"], c["speed"]
sys.stderr.write("ready 16000\n"); sys.stderr.flush()
out = sys.stdout.buffer
pos = int(max(0.0, time.time() - t0) * speed * 16000)
while True:
    target = int((time.time() - t0) * speed * 16000)
    if target > pos:
        t = np.arange(pos, target) / 16000.0
        k = np.floor(t); w = t - k
        f = 300.0 + (k % 128) * 12.5
        v = np.where(w < 0.65, 0.25 * np.sin(2 * np.pi * f * w), 0.0)
        try:
            out.write((v * 32767).astype("<i2").tobytes()); out.flush()
        except (BrokenPipeError, OSError):
            break
        pos = target
    time.sleep(0.02)
'''

SCENARIOS = [
    # (name, area, function, quick?)
    ("clean meeting, both sources", "baseline", s_clean, True),
    ("kill -9 while recording (37 s)", "process death", s_kill_early, True),
    ("kill -9 while recording, both sources (233 s)", "process death", s_kill_late, False),
    ("kill -9 while a chunk is half written", "process death", s_kill_chunk_save, True),
    ("kill -9 while a tail is half written", "process death", s_kill_tail_save, False),
    ("kill -9 inside Stop (before the end is stored)", "process death", s_kill_stop, True),
    ("kill -9 while a chunk is transcribed live", "process death", s_kill_live_transcribe, False),
    ("kill -9 between storing lines and their commit", "process death", s_kill_commit, True),
    ("kill -9 between commit and marking the file", "process death", s_kill_rename, False),
    ("kill -9 while finishing after Stop", "process death", s_kill_finishing, True),
    ("kill -9 while the notes are written", "process death", s_kill_notes, True),
    ("kill -9 twice (recording, then recovery)", "process death", s_kill_twice, False),
    ("kill -9 during Transcribe again (resumed meeting)", "process death", s_kill_retranscribe, True),
    ("kill -9 of the microphone helper mid-meeting", "process death", s_kill_mic_helper, True),
    ("kill -9 of Waffler leaves no microphone helper running", "process death", s_kill_app_leaves_no_helper, True),
    ("quit during recording", "system", s_quit, True),
    ("3 h meeting, Me 100 ppm fast", "long meeting", lambda r: s_long(r, 3.0), False),
    ("30 min meeting, Me 100 ppm fast", "long meeting", lambda r: s_long(r, 0.5), True),
    ("1 h meeting, Me 300 ppm fast, Them 200 ppm slow", "long meeting",
     lambda r: s_long(r, 1.0, mic_ppm=300.0, system_ppm=-200.0), False),
    ("Me and Them never pause together (20 min)", "long meeting", s_never_pause_together, True),
    ("microphone unplugged for 30 s", "devices", s_mic_unplugged, True),
    ("microphone fails to open at the start", "devices", s_mic_fails_to_open, True),
    ("both sources fail to open", "devices", s_both_fail, True),
    ("microphone sends only zeros", "devices", s_mic_zeros, True),
    ("computer sound silent the whole time", "devices", s_system_silent, False),
    ("disk full for a minute while recording", "disk", s_disk_full_while_recording, True),
    ("disk full and service down, then both back", "disk", s_disk_full_and_service_down, True),
    ("disk full, then kill -9", "disk", s_disk_full_then_kill, False),
    ("disk full 15 min, 2 MB ceiling: oldest to the temporary folder", "disk", s_disk_full_spills, True),
    ("disk full, audio in the temporary folder, then kill -9", "disk", s_disk_full_spill_then_kill, False),
    ("disk full and the temporary folder full too", "disk", s_disk_full_nowhere, True),
    ("database locked at Stop", "disk", s_db_locked_at_stop, True),
    ("database damaged before start", "disk", s_db_damaged, True),
    ("one waiting chunk corrupt", "disk", s_corrupt_chunk, False),
    ("odd characters in the data folder path", "disk", s_odd_path, True),
    ("computer asleep 12 h mid-meeting (Windows clock)", "system", s_sleep, True),
    ("wall clock jumps back 1 h and forward 1 day", "system", s_wall_clock_jumps, False),
    ("two starts at once", "system", s_two_starts, True),
    ("Stop pressed twice at once", "system", s_two_stops, True),
    ("transcription service down, back after Stop", "providers", s_service_down, True),
    ("429 on every other request", "providers", s_rate_limited, False),
    ("500 on every third request", "providers", s_server_errors, True),
    ("network drop on every other request", "providers", s_network_drops, False),
    ("garbage answer once", "providers", s_garbage, True),
    ("one chunk refused every time", "providers", s_refused_chunk, True),
    ("an answer with no words once (asked again)", "providers", s_empty_once, True),
    ("one chunk answered with no words every time", "providers", s_empty_chunk, True),
    ("very slow service (6 s a request, chunks queue)", "providers", s_slow_service, False),
    ("notes writer down, back later", "providers", s_notes_down, True),
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--quick", action="store_true", help="the shorter matrix (about five minutes)")
    ap.add_argument("--only", default="", help="comma-separated parts of scenario names")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--keep", action="store_true", help="keep each scenario's folder")
    ap.add_argument("--speed", type=float, default=5.0, help="how much faster than real time meetings play")
    ap.add_argument("--root", default="", help="where the scenarios' folders go (a new temporary folder)")
    ap.add_argument("--live", action="store_true", help="live words on throughout, with a stand-in as heavy as a decode")
    args = ap.parse_args()
    if args.live:
        os.environ["WAFFLER_SOAK_LIVE"] = "1"             # each scenario's own process reads it
    chosen = [s for s in SCENARIOS if (not args.quick or s[3])]
    if args.only:
        words = [w.strip().lower() for w in args.only.split(",") if w.strip()]
        chosen = [s for s in SCENARIOS if any(w in s[0].lower() for w in words)]
    if args.list:
        for name, area, _, quick in SCENARIOS:
            print(f"{area:14s} {'q' if quick else ' '} {name}")
        return 0
    results: list[Result] = []
    root = Path(tempfile.mkdtemp(prefix="waffler-soak-", dir=args.root or None))
    print(f"soak folder {root}", flush=True)
    for i, (name, area, fn, _) in enumerate(chosen, 1):
        run = Run(root / f"{i:02d}", args.speed)
        run.dir.mkdir(parents=True)
        t = time.time()
        try:
            ok, detail = fn(run)
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e} ({traceback.format_exc().splitlines()[-2].strip()})"
        r = Result(name, area, bool(ok), detail, time.time() - t)
        results.append(r)
        print(f"  {'PASS' if r.ok else 'FAIL'}  {area:14s} {name}  [{r.seconds:.0f} s]\n        {detail}", flush=True)
        if not args.keep and r.ok:
            shutil.rmtree(run.dir, ignore_errors=True)
    width = max(len(r.name) for r in results)
    print("\n" + "-" * (width + 30))
    print(f"{'scenario':{width}s}  {'area':14s} result")
    print("-" * (width + 30))
    for r in results:
        print(f"{r.name:{width}s}  {r.area:14s} {'PASS' if r.ok else 'FAIL'}")
    failed = [r for r in results if not r.ok]
    print("-" * (width + 30))
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed")
    if not args.keep and not failed:
        shutil.rmtree(root, ignore_errors=True)
    elif failed:
        print(f"failed scenarios' folders kept under {root}")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) > 3 and sys.argv[1] == "--child":
        run_dir = Path(sys.argv[2])
        spec_ = json.loads(sys.argv[3])
        (run_dir / "spec.json").write_text(json.dumps(spec_))
        sys.exit(_child(run_dir, spec_))
    sys.exit(main())

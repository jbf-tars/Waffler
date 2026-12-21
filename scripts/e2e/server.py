"""Waffler's meetings engine, run on its own for the end-to-end check.

Everything the Meetings tab uses is real: the controller and engine
(src/meetings_ctl.py, src/meetings), the bridge the page calls
(src/meetings_bridge.py), the recorder with its real microphone and
computer-sound source classes, the store on disk, the retry loop, sync. What
is not real, and why:

* The capture helpers are scripts/e2e/fake_capture.py (they play WAV files
  through the same pipe protocol), so no microphone or Screen Recording
  permission is needed. Capture itself is not proven here.
* Speech to text is a stand-in that knows the script (FakeTranscriber):
  it finds where the audio it is given sits in the meeting and returns the
  lines said there, with their times, and nothing for audio that has been
  silenced. No paid service is called.
* The notes' writer is a stand-in (fake_writer) that picks transcript lines
  by keyword and cites their numbers as a model is asked to.

It answers the page's calls on POST /bridge exactly as Waffler's window
does (window.pywebview.api.meetings_api), serves the built page and a
stand-in window (`/`), and has /control/... for the check to inject faults.

    python scripts/e2e/server.py RUN_DIR PORT

RUN_DIR holds data/, meetings/, home/, control/ and audio/ (from
make_audio.py). Only 127.0.0.1 is listened on.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
RUN = Path(sys.argv[1]).resolve()
PORT = int(sys.argv[2])

# ── isolation: set before anything of Waffler's is imported ─────────────────
for sub in ("data", "meetings", "home", "home/Desktop", "control"):
    (RUN / sub).mkdir(parents=True, exist_ok=True)
for k in list(os.environ):
    if k.endswith("_API_KEY") or k in ("NATTER_HOME",):
        os.environ.pop(k)
os.environ.update(WAFFLER_DATA_DIR=str(RUN / "data"), WAFFLER_MEETINGS_HOME=str(RUN / "meetings"),
                  HOME=str(RUN / "home"), NATTER_NO_KEYRING="1",
                  USERPROFILE=str(RUN / "home"))       # Windows' home (Path.home() reads it there, not HOME)
py = sys.executable
cap = HERE / "fake_capture.py"
os.environ["MEETINGS_MIC_COMMAND"] = f"'{py}' '{cap}' '{RUN / 'audio' / 'mic.wav'}' '{RUN / 'control'}' mic 48000"
sysaudio = RUN / "control" / "natter-sysaudio"
sysaudio.write_text(f"#!/bin/sh\nexec '{py}' '{cap}' '{RUN / 'audio' / 'system.wav'}' '{RUN / 'control'}' system 48000\n")
sysaudio.chmod(0o755)
os.environ["NATTER_SYSAUDIO"] = str(sysaudio)
sys.path.insert(0, str(REPO / "src"))          # as app.py does
sys.path.insert(0, str(REPO))

import numpy as np  # noqa: E402
import soundfile as sf  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import standin  # noqa: E402

T_IMPORT = time.time()
from src import meetings_bridge, meetings_ctl  # noqa: E402
from src.meetings import export_md  # noqa: E402

if sys.platform == "win32":
    # On Windows what the computer plays is WASAPI loopback (SystemSource),
    # not a helper process, so the stand-in is given to the recorder through
    # the Mac source's pipe protocol (MacSystemSource with a command). The real
    # loopback, which would record whatever this PC is playing, is never opened.
    from src.meetings import recorder as _recorder

    class _StandInComputerSound(_recorder.MacSystemSource):
        @staticmethod
        def supported() -> bool:
            return True

        def __init__(self):
            super().__init__(command=[py, str(cap), str(RUN / "audio" / "system.wav"), str(RUN / "control"),
                                      "system", "48000"])
    _recorder.SystemSource = _StandInComputerSound

LOG = RUN / "server.log"


def log(msg: str) -> None:
    with open(LOG, "a") as fh:
        fh.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


# ── stand-ins ────────────────────────────────────────────────────────────────
SCRIPT = json.loads((RUN / "audio" / "script.json").read_text())
RATE = 16000
DEC = 8                                       # located at 2 kHz, then exactly


class FakeTranscriber:
    """Speech to text that knows the script. Faults on request: `fail_next`
    calls raise as a provider's 503 would."""

    def __init__(self):
        self.tracks = {}
        for name in ("mic", "system"):
            a, _ = sf.read(str(RUN / "audio" / f"{name}.wav"), dtype="float32")
            self.tracks[name] = a
        self.fail_next = 0
        self.fail_always = False
        self.calls = 0
        self.spans = {}                       # each line's sentences, timed (standin.sentence_spans)
        self.lock = threading.Lock()

    def locate(self, audio: np.ndarray):
        """(track, offset seconds, score) where `audio` sits in the meeting."""
        best = ("", 0.0, 0.0)
        q = audio[::DEC].astype(np.float64)
        if not np.any(q):
            return best
        for name, track in self.tracks.items():
            t = track[::DEC].astype(np.float64)
            n = 1 << int(np.ceil(np.log2(len(t) + len(q))))
            corr = np.fft.irfft(np.fft.rfft(t, n) * np.conj(np.fft.rfft(q, n)), n)[:len(t)]
            k = int(np.argmax(corr))
            seg = t[k:k + len(q)]
            # Measured where the piece has sound: a span silenced because a
            # line in it was deleted is zeros, and must not count against it.
            heard = np.abs(q) > 1e-6
            seg = seg[:len(heard)] * heard[:len(seg)]
            score = float(corr[k] / (np.linalg.norm(q) * (np.linalg.norm(seg) + 1e-9) + 1e-9))
            if score > best[2]:
                best = (name, k * DEC / RATE, score)
        return best

    def __call__(self, audio, provider, model, language):
        with self.lock:
            self.calls += 1
            if self.fail_always or self.fail_next > 0:
                self.fail_next = max(0, self.fail_next - 1)
                log(f"transcribe: failing on purpose (call {self.calls})")
                raise RuntimeError("503 Service Unavailable")
        track, off, score = self.locate(audio)
        if score < 0.5:
            log(f"transcribe: audio not found in the meeting (score {score:.2f})")
            return []
        length = len(audio) / RATE
        out = []
        for line in SCRIPT["lines"]:
            if line["track"] != track or line["end_s"] <= off or line["start_s"] >= off + length:
                continue
            # The sentences that lie in this piece (standin.py): a line a
            # chunk cut runs through, at a pause inside it, is written down
            # in both pieces, a part in each, as a model would.
            key = (line["track"], line["start_s"])
            if key not in self.spans:
                self.spans[key] = standin.sentence_spans(line["text"], line["start_s"], line["end_s"],
                                                         self.tracks[track], RATE)
            got = standin.pick(self.spans[key], off, length)
            if got is None:
                continue
            text, a, b = got
            under = audio[int(max(0.0, a) * RATE):int(b * RATE)]
            if len(under) == 0 or np.mean(np.abs(under) > 0.01) < 0.15:
                continue                       # silenced (a deleted line): nothing is heard there
            out.append({"start": max(0.0, a), "end": b, "text": text, "avg_logprob": -0.2,
                        "no_speech_prob": 0.01})
        log(f"transcribe: {track} at {off:.1f}s for {length:.1f}s: {len(out)} lines (score {score:.2f})")
        return out


TRANSCRIBE = FakeTranscriber()
WRITER = {"calls": 0, "fail_next": 0, "asked": []}

_NUMBERED = re.compile(r"^\[(\d+)(?:\s+[\d:]+)?\]\s*(?:(.+?):\s)?(.*)$")
_STOP = set("the a an and or to of in on for is it we i you be that this what was with at by as are".split())


def _numbered(text: str) -> list[tuple[int, str]]:
    out = []
    for raw in text.splitlines():
        m = _NUMBERED.match(raw.strip())
        if m:
            out.append((int(m.group(1)), m.group(3)))
    return out


def _find(lines, *words) -> int | None:
    for n, t in lines:
        low = t.lower()
        if all(w in low for w in words):
            return n
    return None


def fake_writer(system: str, messages: list) -> str:
    """Notes, answers and the rest, as a model would shape them, built from
    the numbered lines it is given. Never calls anyone."""
    WRITER["calls"] += 1
    if WRITER["fail_next"] > 0:
        WRITER["fail_next"] -= 1
        raise RuntimeError("503 Service Unavailable")
    user = messages[-1]["content"]
    whole = "\n".join(m["content"] for m in messages)
    WRITER["asked"].append(user[:200])
    if "<transcript>" in user:                        # the notes
        lines = _numbered(user)
        pts = []
        for words, text in ((("twenty eighth", "instead"), "Launch moves from 14 March to 28 March"),
                            (("nine days",), "App store review took 9 days last time"),
                            (("draft ready by the twenty first",), "Priya drafts the pricing page by 21 March"),
                            (("twenty percent for the first month",), "20% annual discount for the first month, then 15%"),
                            (("launch blocker",), "The sign in fix is a launch blocker"),
                            (("rota by friday",), "Tom sends the support rota by Friday"),
                            (("second quote by next tuesday",), "Tom gets a second video quote by next Tuesday")):
            n = _find(lines, *words)
            pts.append(f"- {text}" + (f" [{n}]" if n else ""))
        tpl = user.split("<transcript>")[0]
        heading = "### Decisions" if "Decisions" in tpl.split("How to structure these notes:")[-1] else "### Launch"
        return "TITLE: Launch plan check-in\n\n" + heading + "\n" + "\n".join(pts[:5]) + \
            "\n\n### Next steps\n" + "\n".join(pts[5:])
    if system.startswith("You help label a meeting transcript"):   # names for Speaker 1, 2
        rows = [ln.split(": ", 1) for ln in user.splitlines() if ": " in ln]
        out = []
        for name, cue in (("Priya", "Thank you Priya"), ("Tom", "Tom, can you get one")):
            for i, (who, text) in enumerate(rows):
                if who == "Me" and cue in text:
                    nxt = next((w for w, _ in rows[i + 1:] if w != "Me"), "")
                    if nxt.startswith("Speaker"):
                        out.append({"speaker": nxt, "name": name, "line": cue})
                    break
        return json.dumps(out)
    if "follow-up email" in user.lower():
        return "Subject: Launch plan\n\nHi both,\n\nThanks for today. The launch moves to 28 March. [1]"
    if "<material>" in whole or "material" in system.lower():  # Ask, one meeting or all
        lines = _numbered(whole)
        q = user.lower()
        if "catch me up" in q:
            pick = lines[-3:]
        elif "decided" in q:
            pick = [x for x in lines if re.search(r"agree|let's|decide", x[1].lower())][-2:]
        elif "ask next" in q:
            pick = [x for x in lines if "?" in x[1]][-2:]
        else:
            words = {w for w in re.findall(r"[a-z]+", q) if w not in _STOP and len(w) > 2}
            scored = sorted(lines, key=lambda x: -len(words & set(re.findall(r"[a-z]+", x[1].lower()))))
            pick = [x for x in scored[:2] if words & set(re.findall(r"[a-z]+", x[1].lower()))] or lines[:2]
        if not pick:
            return "The meetings don't say."
        return "\n".join(f"- {t[:90]} [{n}]" for n, t in pick)
    return "OK"


# ── the engine, as Waffler makes it ─────────────────────────────────────────
meetings_ctl._share_waffler_keys = lambda: None
# The stand-ins go in as the engine is made, as tests do (Service's own
# arguments), so a meeting finished at start-up already uses them.
from src.meetings import service as _service  # noqa: E402

_RealService = _service.Service


def _live_burner(audio, language):
    """Live words in the check (e2e_meeting_check.py --live): a window written
    down in as long as a quick decode takes on a processor, answering with words."""
    import numpy as np
    a = np.full((256, 256), 0.5, dtype=np.float32)
    end = time.perf_counter() + 0.3
    while time.perf_counter() < end:
        a = np.tanh(a @ a.T * 1e-3)
    return [{"start": 0.0, "end": len(audio) / 16000, "text": "Words heard while it records, as a draft.",
             "avg_logprob": -0.2, "no_speech_prob": 0.02}]


class _Service(_RealService):
    def __init__(self, *a, **k):
        k.setdefault("transcribe_backend", TRANSCRIBE)
        k.setdefault("llm_backend", fake_writer)
        if os.environ.get("WAFFLER_E2E_LIVE") == "1":
            k.setdefault("live_backend", _live_burner)
        super().__init__(*a, **k)
        if os.environ.get("WAFFLER_E2E_LIVE") == "1":
            def page():                   # the Meetings page, asking for them 4 times a second
                while True:
                    try:
                        self.live.state()
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(0.25)
            threading.Thread(target=page, daemon=True, name="e2e-page").start()


_service.Service = _Service
# The page's "write the notes again" asks which writer there is before
# starting (meetings_bridge enhance). The stand-in writer is that writer.
from src.meetings import llm as _llm  # noqa: E402

_llm.resolve_provider = lambda settings=None: "custom"
changes = {"n": 0}
CTL = meetings_ctl.MeetingsController(log=log, on_change=lambda: changes.__setitem__("n", changes["n"] + 1))
T0 = time.time()
SVC = CTL._svc()
ENGINE_READY_S = time.time() - T0
REVEALED = []
export_md.reveal = lambda path: REVEALED.append(str(path))
log(f"engine ready in {ENGINE_READY_S:.2f}s (imports {T0 - T_IMPORT:.2f}s)")


ASSIST = {}


def _assist(q: dict) -> dict:
    """The real MeetingAssist on this engine, with the programs holding the
    microphone and its clock given by the check (the layer just above
    src/mic_users.py), and its pills recorded instead of shown.
    ?holders=zoom,chrome  &advance=SECONDS (ticks a second at a time)
    &action=meeting_record|meeting_not_now|meeting_finish:<id>  &setting=0|1"""
    from src import call_watch, meeting_assist
    if not ASSIST:
        ASSIST["now"] = time.time()
        ASSIST["holders"] = []
        ASSIST["shown"] = []
        ASSIST["settings"] = {}
        ASSIST["obj"] = meeting_assist.MeetingAssist(
            CTL, lambda: ASSIST["settings"],
            show=lambda kind, heading, body, buttons, secs: ASSIST["shown"].append(
                {"kind": kind, "heading": heading, "body": body, "buttons": [b["label"] for b in buttons],
                 "actions": [b["action"] for b in buttons]}),
            holders=lambda: ASSIST["holders"], own_pids={os.getpid()}, clock=lambda: ASSIST["now"],
            run_later=lambda fn: fn(), log=log)
    a = ASSIST["obj"]
    known = {"zoom": call_watch.MicUser(9001, "us.zoom.xos", "zoom.us"),
             "chrome": call_watch.MicUser(9002, "com.google.Chrome", "Google Chrome"),
             "self": call_watch.MicUser(os.getpid(), "", "Python")}
    if "holders" in q:
        ASSIST["holders"] = [known[h] for h in q["holders"].split(",") if h in known]
    if "setting" in q:
        ASSIST["settings"] = {**ASSIST["settings"], meeting_assist.DETECT_SETTING: q["setting"] == "1"}
    if q.get("calendar") == "1":
        # The calendar on, read through the real MacCalendar, with the helper's
        # answer made up here (no calendar permission is asked for).
        from src import calendar_events
        now = ASSIST["now"]
        events = [{"id": "evt-e2e", "title": "Launch plan check-in", "start": now + 50, "end": now + 1850,
                   "all_day": False, "attendees": [
                       {"name": "Priya Shah", "email": "priya@example.com", "me": False},
                       {"name": "Tom Reed", "email": "tom@example.com", "me": False},
                       {"name": "Me", "email": "me@example.com", "me": True}]}]

        class Done:
            def __init__(self, out):
                self.stdout = json.dumps(out)

        def run(args, **kw):
            if args[1] == "events":
                return Done({"status": "ready", "events": events})
            return Done({"status": "ready"})
        a._calendar = calendar_events.MacCalendar(path=Path(__file__), run=run)
        ASSIST["settings"] = {**ASSIST["settings"], meeting_assist.CALENDAR_SETTING: True}
        a._next_calendar = 0.0
    for _ in range(int(float(q.get("advance", 0)))):
        ASSIST["now"] += 1.0
        a.tick()
    if "action" in q:
        a.on_action(q["action"])
    return {"shown": ASSIST["shown"], "state": CTL.state(), "watch": repr(a.watch._rec), "now": ASSIST["now"]}


def CTL_ACCOUNT():
    from src import meetings_ctl
    return meetings_ctl._account()


def _clock(t0: float | None = None, speed: float = 1.0) -> dict:
    c = {"t0": time.time() if t0 is None else t0, "speed": speed}
    (RUN / "control" / "clock.json").write_text(json.dumps(c))
    return c


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(REPO / "ui"), **k)

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path in ("/", "/window.html"):
            data = (HERE / "window.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path.startswith("/control/"):
            return self._json(self._control(self.path))
        return super().do_GET()

    def _control(self, path: str) -> dict:
        from urllib.parse import parse_qs, urlsplit
        p = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(p.query, keep_blank_values=True).items()}
        what = p.path[len("/control/"):]
        if what == "clock":
            return _clock(float(q["t0"]) if "t0" in q else None, float(q.get("speed", 1.0)))
        if what == "fail_transcribe":
            TRANSCRIBE.fail_next = int(q.get("n", 1))
            TRANSCRIBE.fail_always = q.get("always") == "1"
            return {"ok": True}
        if what == "fail_writer":
            WRITER["fail_next"] = int(q.get("n", 1))
            return {"ok": True}
        if what == "fault":                            # drop-mic, stall-system, ...
            f = RUN / "control" / q["name"]
            if q.get("off") == "1":
                f.unlink(missing_ok=True)
            else:
                f.write_text("1")
            return {"ok": True}
        if what == "retry_now":
            SVC._wake_all = True
            SVC._retry_wake.set()
            return {"ok": True}
        if what == "assist":                           # "Record this call?" (src/meeting_assist.py)
            return _assist(q)
        if what == "sync":                           # "Sync now" (needs WAFFLER_ACCOUNT_SERVER and account.json)
            return CTL.sync_now()
        if what == "team":                           # Settings, Account: the app's own team calls (src/account.py)
            ans = getattr(CTL_ACCOUNT(), "team_" + q.pop("do"))(**q)
            if ans.get("ok"):
                CTL.team_changed(ans.get("team"))
            return ans
        if what == "retries":
            return {"retries": SVC.store.retries()}
        if what == "info":
            return {"pid": os.getpid(), "engine_ready_s": ENGINE_READY_S, "transcribe_calls": TRANSCRIBE.calls,
                    "writer_calls": WRITER["calls"], "revealed": REVEALED, "changes": changes["n"],
                    "busy": CTL.busy(), "down": repr({k: {kk: vv for kk, vv in v.items() if kk != "held"} for k, v in SVC.recorder._down.items()}), "heard": repr(SVC.recorder._last_heard)}
        if what == "shutdown":                         # Waffler quitting: every way out comes here first
            CTL.shutdown()
            threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
            return {"ok": True}
        return {"error": "unknown"}

    def do_POST(self):
        if self.path != "/bridge":
            return self.send_error(404)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        self._json(meetings_bridge.handle(CTL, body.get("method"), body.get("path"), body.get("body"),
                                          waffler_theme=body.get("theme", "dark")))

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    if not (RUN / "control" / "clock.json").exists():
        _clock()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"ready {PORT} pid {os.getpid()}", flush=True)
    srv.serve_forever()

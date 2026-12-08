"""Made-up states of the check before a meeting, from the real check.

    python scripts/preflight_views.py OUT.json

Runs src/preflight.py end to end with stand-ins (no microphone, no speaker,
no network, no provider: the same kind of stand-ins tests/test_preflight.py
uses) in a throwaway data folder, and writes what the window would be given
for each picture scripts/preflight_pictures.cjs draws: all green, a
microphone problem (the louder microphone offered), the computer-sound
permission off, and a moment while it listens. Nothing of anyone's is read.
"""
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ["WAFFLER_DATA_DIR"] = tempfile.mkdtemp(prefix="waffler-preflight-pictures-")
os.environ["NATTER_NO_KEYRING"] = "1"
for name in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "WAFFLER_MEETINGS_HOME", "NATTER_HOME"):
    os.environ.pop(name, None)
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

import preflight as pf  # noqa: E402
from meetings import audioproc, keys  # noqa: E402
from meetings import transcribe as mt  # noqa: E402
from meetings.store import Store  # noqa: E402

RATE = 16000
mt.uses_plus = lambda: False
keys.get_key = lambda p: "made-up" if p == "groq" else None
pf.reachable = lambda *a, **k: True


def speech(seconds, scale=1.0):
    t = np.arange(int(seconds * RATE)) / RATE
    tone = 0.2 * np.sin(2 * np.pi * 220 * t)
    gate = (np.sin(2 * np.pi * 0.8 * t) > -0.3).astype(np.float32)
    return (tone * gate * scale).astype(np.float32)


class Mic:
    def __init__(self, audio, fail=None):
        self.name = "mic"
        self.audio, self.pos, self.fail, self.problem = audio, 0, fail, ""

    def start(self):
        if self.fail:
            raise RuntimeError(self.fail)

    def stop(self):
        pass

    def pull(self):
        out = self.audio[self.pos:self.pos + 1600]
        self.pos += len(out)
        return out


class System:
    def __init__(self, fail=None):
        self.name, self.fail, self.problem = "system", fail, ""
        self.queue = np.zeros(0, dtype=np.float32)

    def start(self):
        if self.fail:
            raise RuntimeError(self.fail)

    def stop(self):
        pass

    def heard(self, wav):
        import io
        import wave
        with wave.open(io.BytesIO(wav)) as w:
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
            rate = w.getframerate()
        self.queue = np.concatenate([self.queue, np.zeros(2400, dtype=np.float32),
                                     audioproc.resample(pcm, rate, RATE).astype(np.float32) * 0.4])

    def pull(self):
        out = np.zeros(800, dtype=np.float32)
        take = self.queue[:800]
        out[:len(take)] += take
        self.queue = self.queue[len(take):]
        return out


class Svc:
    __module__ = "meetings.stand_in"

    def __init__(self, store, sources):
        self.store, self.notices, self.transcribe_backend = store, [], None
        self.recorder = type("R", (), {})()
        self.recorder._source_factory = lambda settings: sources
        self.recorder._worker = threading.current_thread()


class Ctl:
    def __init__(self, svc, synced_s=180):
        self._service = svc
        self.synced = datetime.fromtimestamp(time.time() - synced_s, timezone.utc).isoformat()

    def state(self):
        return {"recording": False}

    def _engine_or_reason(self):
        return self._service, ""

    def sync_state(self):
        return {"syncing": False, "last_synced_at": self.synced, "error": ""}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        self.t += 0.002
        return self.t

    def sleep(self, s):
        self.t += s


def run(mic, system, others=None, mics=None):
    store = Store()
    store.set_settings({"llm_provider": "groq", "auto_enhance": True})
    svc = Svc(store, [mic, system])
    clock = Clock()
    others = others or {}
    deps = pf.Deps(
        controller=Ctl(svc), play=lambda wav: system.heard(wav), deafen=lambda s: None,
        hotkey=lambda: {"alive": True, "two_taps": True, "key": "Fn"},
        mic_source=lambda device: others.get(device) or Mic(speech(1.6)),
        microphones=lambda: mics or [{"name": "MacBook Pro Microphone", "default": True}],
        transcribe=lambda audio, settings: ([{"text": "Waffler, check my microphone."}], "groq"),
        engine=lambda s: {"kind": "cloud", "name": "Groq", "id": "groq"}, mic_permission=lambda: "granted",
        disk_usage=lambda p: type("U", (), {"free": 186e9})(), connect=lambda h, p, t: True,
        signed_in=lambda: True, local_writer_ready=lambda: True, platform="darwin",
        clock=clock, sleep=clock.sleep)
    pf._current = None
    pf.start(deps, "settings")
    while pf._current.phase == "running":
        time.sleep(0.01)
    return pf._current.view()


def meetings_page() -> dict:
    """The Meetings tab's own start-up answers, from Waffler's real bridge
    (src/meetings_bridge.py) on the empty throwaway data folder: its empty
    state. A made-up Groq key is marked as set, so the page offers to record."""
    try:
        from src import meetings_bridge
        from src.meetings.service import Service
        from src.meetings.store import Store as SrcStore
        from src.meetings_ctl import MeetingsController
    except ImportError:
        return {}
    ctl = MeetingsController()
    ctl._service = Service(store=SrcStore(), source_factory=lambda s: [],
                           transcribe_backend=lambda *a: [])
    out = {}
    for path in ("/app", "/state", "/notes?q=&folder=", "/people", "/folders", "/known-people", "/devices"):
        reply = meetings_bridge.handle(ctl, "GET", path, None, waffler_theme="dark")
        out[path.split("?")[0]] = reply.get("body") if isinstance(reply, dict) else None
    app = out.get("/app") or {}
    keys_ = app.get("keys") or {}
    keys_.setdefault("groq", {"set": True, "hint": "", "source": "waffler"})["set"] = True
    app["keys"] = keys_
    if isinstance(app.get("local"), dict):
        app["local"]["speech"] = True
    try:
        ctl._service.close()
    except Exception:  # noqa: BLE001
        pass
    return out


def main(out_path):
    tail = np.zeros(int(1.4 * RATE), dtype=np.float32)
    views = {}
    views["ready"] = run(Mic(np.concatenate([speech(1.6), tail])), System())
    views["mic"] = run(Mic(np.zeros(int(3 * RATE), dtype=np.float32) + 2e-5), System(),
                       others={"Studio USB Mic": Mic(np.concatenate([speech(1.6), tail]))},
                       mics=[{"name": "MacBook Pro Microphone", "default": True}, {"name": "Studio USB Mic"}])
    views["sound"] = run(Mic(np.concatenate([speech(1.6), tail])),
                         System(fail="permission: allow Waffler in System Settings → Privacy & Security → "
                                     "Screen & System Audio Recording"))
    # A moment while it listens: the microphone line running, the rest under way.
    listening = json.loads(json.dumps(views["ready"]))
    listening.update(phase="running", step="mic", verdict=None,
                     mic={"step": "listening", "level": 0.6, "left_s": 2.0, "device": "MacBook Pro Microphone",
                          "engine": ""}, sound={"step": "waiting"})
    for row in listening["items"]:
        if row["id"] == "mic":
            row.update(state="running", line="Listening.", fix=None)
        elif row["id"] == "sound":
            row.update(state="waiting", line="", fix=None)
        elif row["id"] in ("notes", "sync"):
            row.update(state="running", line="", fix=None)
        for k in ("heard", "how", "device", "kept"):
            row.pop(k, None)
    views["running"] = listening
    idle = pf.idle_view(pf.Deps(controller=Ctl(None), engine=lambda s: {"kind": "cloud", "name": "Groq"}))
    idle.update(engine={"kind": "cloud", "name": "Groq", "id": "groq"},
                cost="Each check sends about 3 seconds of your voice to Groq to be written down.",
                last={"at": time.time() - 9 * 60, "kind": "ready", "fails": 0, "warns": 0, "ago": "9 minutes ago"},
                offer={"available": True, "on": False, "calendar_on": True}, busy="")
    views["idle"] = idle
    views["meetings"] = meetings_page()
    Path(out_path).write_text(json.dumps(views, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: (v.get("verdict") or {}).get("title", v.get("phase")) for k, v in views.items()}))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "preflight_views.json")

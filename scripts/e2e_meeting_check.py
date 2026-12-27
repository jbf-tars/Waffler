"""The meeting recorder, end to end, before a release.

Runs Waffler's real meetings engine and Meetings page on their own (a data
folder, a home folder and a port of their own: the installed Waffler and its
data are never touched) and plays a six-minute, three-voice meeting into it
through the capture helpers' own pipe protocol. Then checks:

  1  record and finish: every line said is in the transcript once, notes are
     written, the meeting is done with no error
  6  notes link to the right words: each linked line's time is when those
     words were said, and on the page the time, the hover quote and the jump
     to the transcript all agree (needs Playwright: skipped if absent)
  12 correct a line, delete a line: the audio under it is silenced, the links
     and Ask still work, and writing the meeting down again does not bring the
     deleted line back
  2  Waffler quitting mid-meeting, and being killed (kill -9) mid-meeting:
     the meeting finishes itself on the next start with what was recorded,
     each line once

What is a stand-in (scripts/e2e/server.py says why): the capture helpers
(no microphone or Screen Recording permission is used), speech to text (it
knows the script) and the notes' writer. No paid service is called.

    python scripts/e2e_meeting_check.py [--speed 3] [--keep] [--no-ui] [--only PART]

--only meeting (1, 6 and 12), quit or kill (2) runs one part, each with its own
folder and port, so the three can run at once.

Exit code 0 when every check passed. On a Mac or on Windows: the voices are
the computer's own (scripts/e2e/make_audio.py), "kill -9" is TerminateProcess
on Windows, and there the stand-in for computer sound replaces the WASAPI
loopback (server.py), so nothing this PC plays is ever recorded.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "e2e"))

from client import Client  # noqa: E402
import make_audio  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""), flush=True)
    return bool(ok)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """scripts/e2e/server.py in a process of its own; only this one is ever
    stopped or killed."""

    def __init__(self, run: Path, port: int):
        self.run, self.port, self.proc = run, port, None
        self.client = Client(port)

    def start(self) -> float:
        t = time.time()
        out = open(self.run / "stdout.log", "a")
        # UTF-8 for its files and output on Windows too (its default there is the code page).
        env = {**os.environ, "PYTHONUTF8": "1"} if sys.platform == "win32" else None
        self.proc = subprocess.Popen([sys.executable, str(HERE / "e2e" / "server.py"), str(self.run), str(self.port)],
                                     stdout=out, stderr=subprocess.STDOUT, env=env)
        while not self.client.alive():
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited: see {self.run / 'stdout.log'}")
            time.sleep(0.1)
        return time.time() - t

    def quit(self) -> None:
        """Waffler quitting the normal way: the meeting is stopped and saved first."""
        try:
            self.client.control("shutdown")
        except Exception:  # noqa: BLE001
            pass
        self.proc.wait(timeout=30)

    def kill9(self) -> None:
        if sys.platform == "win32":
            self.proc.kill()                    # TerminateProcess: no clean-up runs, as with kill -9
        else:
            os.kill(self.proc.pid, signal.SIGKILL)
        self.proc.wait(timeout=10)
        # Its capture helpers lose their parent; they stop when their stdin closes.

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def record(c: Client, seconds: float, speed: float) -> str:
    c.control("clock", speed=speed)
    t = time.time()
    r = c.data("POST", "/record/start", {})
    print(f"     record started in {time.time() - t:.2f} s", flush=True)
    time.sleep(seconds / speed)
    return r["note"]["id"]


def said_index(script: dict) -> dict:
    return {line["text"]: line for line in script["lines"]}


def whole_lines(segments: list[dict], script: dict) -> list[str]:
    """The transcript's lines in the order said, with a script line that a
    chunk cut ran through (a sentence or more written down in each chunk)
    joined back, so each line said can be found whole and counted once."""
    lines = [line["text"] for line in script["lines"]]
    out = []
    for source in sorted({s["source"] for s in segments}):
        buf = None
        for seg in sorted((s for s in segments if s["source"] == source), key=lambda s: s["start_s"]):
            text = seg["text"]
            if buf is not None:
                joined = buf[1] + " " + text
                if any(t == joined or t.startswith(joined + " ") for t in lines):
                    buf = (buf[0], joined)
                    if joined in lines:
                        out.append(buf)
                        buf = None
                    continue
                out.append(buf)
                buf = None
            if text not in lines and any(t.startswith(text + " ") for t in lines):
                buf = (seg["start_s"], text)
            else:
                out.append((seg["start_s"], text))
        if buf is not None:
            out.append(buf)
    return [t for _, t in sorted(out)]


def check_record_and_finish(c: Client, script: dict, speed: float) -> str:
    print("1  record, finish, notes", flush=True)
    nid = record(c, script["length_s"] + 1, speed)
    state = c.data("GET", "/state")
    check("recording runs with both sources", state["recording"] and sorted(state["sources"]) == ["mic", "system"],
          str(state["sources"]))
    check("no warnings during a clean recording", not state["warnings"], str(state["warnings"]))
    live = os.environ.get("WAFFLER_E2E_LIVE") == "1"
    if live:                                      # --live: drafts on the page while it records
        words = state.get("live") or {}
        check("live words shown while recording", words.get("state") == "on" and bool(words.get("lines")),
              f"{words.get('state')}, {len(words.get('lines') or [])} lines")
    c.data("POST", "/record/stop", {})
    note = c.wait_note(nid, lambda n: n["status"] != "processing", timeout=300)
    if live:
        check("live words never stored, gone after the meeting",
              not any("as a draft" in s["text"] for s in note["segments"]) and not c.data("GET", "/state").get("live"),
              f"{len(note['segments'])} lines")
    texts = whole_lines(note["segments"], script)
    want = [line["text"] for line in script["lines"]]
    check("status is ready, no error", note["status"] == "ready" and not note["error"],
          f"{note['status']} {note['error']!r}")
    check("every line said is in the transcript", set(want) <= set(texts),
          f"{len(set(want) - set(texts))} missing")
    check("no line twice", len(texts) == len(set(texts)), f"{len(texts)} lines, {len(set(texts))} different")
    check("notes written, with a title", bool(note["summary"].strip()) and bool(note["title"]), note["title"])
    # Lines in the order they were said.
    by = said_index(script)
    order = [by[t]["start_s"] for t in texts if t in by]
    check("transcript in the order it was said", order == sorted(order))
    return nid


def check_links(c: Client, nid: str, script: dict, run: Path, ui: bool, speed: float) -> None:
    print("6  notes link to the right words", flush=True)
    note = c.data("GET", f"/notes/{nid}")
    by = said_index(script)
    links = note["links"]
    check("notes lines have links", len(links) >= 5, f"{len(links)} linked lines")
    # Where each side's lines sit against the script: one steady offset per
    # side (what was said before a helper opened is never heard). A link is
    # right when its time is its line's time in this meeting.
    offs: dict[str, list[tuple[float, dict]]] = {}
    for s in note["segments"]:
        if s["text"] in by:
            offs.setdefault(s["source"], []).append((s["start_s"] - by[s["text"]]["start_s"], by[s["text"]]))
    med = {k: sorted(o for o, _ in v)[len(v) // 2] for k, v in offs.items()}
    # A line that a chunk cut runs through is given whole to one chunk by the
    # stand-in transcriber, starting where that chunk starts (so is one begun
    # before its side's helper opened): those are counted, not judged. Every
    # other line must keep its side's offset. How many a cut runs through
    # depends on the voices (Windows' pause longer inside a line), so it is a
    # count, and most lines must still be judged.
    cuts = sorted({int(f.name.split("_")[1]) / 1000
                   for f in (run / "meetings" / "audio" / nid).glob("s*_*.flac")})
    judged, through = [], 0
    for side, rows in offs.items():
        for o, line in rows:
            a, b = line["start_s"] + med[side], line["end_s"] + med[side]      # where it sits in the recording
            if a < 0 or any(a < c < b for c in cuts):
                through += 1
            else:
                judged.append(abs(o - med[side]))
    off = sum(1 for d in judged if d > 0.5)
    total = len(judged) + through
    check("each side's lines keep one steady offset (every line no chunk cut runs through, within 0.5 s)",
          off == 0 and len(judged) >= 0.7 * total,
          f"{off} of {len(judged)} off; {through} of {total} cut through, not judged")
    skew = abs(med.get("mic", 0.0) - med.get("system", 0.0))
    if speed == 1.0:
        check("Me and Them line up with each other (within 0.5 s)", skew <= 0.5, f"{skew:.2f} s")
    else:
        check("Me and Them line up (checked at --speed 1 only)", True, f"{skew:.2f} s at speed {speed:g}")
    # Each link names transcript lines by id: the line must be in the
    # transcript with the same time and words (the page shows that time).
    segs = {s["id"]: s for s in note["segments"]}
    bad = [q for quotes in links.values() for q in quotes
           if q["id"] not in segs or abs(segs[q["id"]]["start_s"] - q["start_s"]) > 0.01
           or segs[q["id"]]["text"][:80] != q["text"][:80]]
    check("each link points at a transcript line, with its time and words", not bad, f"{len(bad)} wrong")
    # ... and at the words that line of the notes is about.
    want = {"launchmovesfrom14marchto28march": "twenty eighth", "tomsendsthesupportrotabyfriday": "rota by Friday",
            "priyadraftsthepricingpageby21march": "twenty first"}
    wrong = [k for k, w in want.items() if k in links and not any(w in q["text"] for q in links[k])]
    check("links point at the words their line is about", not wrong and all(k in links for k in want), str(wrong))
    if not ui:
        check("page: time, hover quote, jump (skipped: --no-ui)", True, "skipped")
        return
    node = shutil.which("node")
    if not node:
        check("page: time, hover quote, jump (skipped: no node)", True, "skipped")
        return
    expect = []
    for line_words, said in (("Launch moves from 14 March to 28 March", "twenty eighth of March instead"),
                             ("Priya drafts the pricing page by 21 March", "draft ready by the twenty first"),
                             ("Tom sends the support rota by Friday", "rota by Friday")):
        seg = next((s for s in note["segments"] if said in s["text"]), None)
        expect.append({"line": line_words, "said": said, "at": seg["start_s"] if seg else 0})
    (run / "expect.json").write_text(json.dumps(expect))
    shots = run / "shots"
    shots.mkdir(exist_ok=True)
    out = subprocess.run([node, str(HERE / "e2e" / "ui_check.cjs"), c.base, nid, str(run / "expect.json"), str(shots)],
                         capture_output=True, text=True, timeout=180, encoding="utf-8", errors="replace",
                         env={**os.environ,
                              "HOME_REAL": os.environ.get("HOME") or os.environ.get("USERPROFILE", "")})
    try:
        result = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        if "Cannot find module" in out.stderr and "playwright" in out.stderr:
            check("page: time, hover quote, jump (skipped: no Playwright)", True, "skipped")
        else:
            check("page check ran", False, (out.stderr or out.stdout)[-300:])
        return
    for item in result["checks"]:
        check("page: " + item["name"], item["ok"], item["detail"])


def check_edit_delete(c: Client, nid: str, script: dict, run: Path) -> None:
    print("12 correct and delete lines", flush=True)
    import numpy as np
    import soundfile as sf
    note = c.data("GET", f"/notes/{nid}")
    segs = note["segments"]
    fix = next(s for s in segs if "nine pounds now" in s["text"])
    gone = next(s for s in segs if "four thousand pounds" in s["text"])
    # The whole script line goes: when a chunk cut ran through it (a sentence
    # written down in each chunk, seen on Windows 8 Dec 2026), every piece of
    # it, or the sentence left behind would be counted as one line too many.
    line_text = next(ln["text"] for ln in script["lines"] if "four thousand pounds" in ln["text"])
    same = sorted((s for s in segs if s["source"] == gone["source"]), key=lambda s: s["start_s"])
    lo = hi = next(k for k, s in enumerate(same) if s["id"] == gone["id"])
    while lo > 0 and " ".join(s["text"] for s in same[lo - 1:hi + 1]) in line_text:
        lo -= 1
    while hi + 1 < len(same) and " ".join(s["text"] for s in same[lo:hi + 2]) in line_text:
        hi += 1
    parts = same[lo:hi + 1]
    new_text = fix["text"].replace("nine pounds", "9 pounds")
    c.data("PATCH", f"/notes/{nid}/segments/{fix['id']}", {"text": new_text})
    c.data("POST", f"/notes/{nid}/segments/delete", {"ids": [p["id"] for p in parts]})
    note = c.data("GET", f"/notes/{nid}")
    texts = [s["text"] for s in note["segments"]]
    check("corrected line shows the new words", new_text in texts)
    check("deleted line is gone", all(p["text"] not in texts for p in parts), f"{len(parts)} piece(s)")
    # The audio under the deleted line is silent now (under each of its pieces).
    folder = run / "meetings" / "audio" / nid
    loud = 0.0
    for piece in parts:
        for f in folder.glob("s*_*.flac"):
            start = int(f.name.split("_")[1]) / 1000
            info = sf.info(str(f))
            if start < piece["end_s"] and start + info.frames / info.samplerate > piece["start_s"]:
                a, rate = sf.read(str(f), dtype="float32")
                lo_i, hi_i = int((piece["start_s"] - start) * rate), int((piece["end_s"] - start) * rate)
                part = a[max(0, lo_i):max(0, hi_i)]
                if len(part):
                    loud = max(loud, float(np.max(np.abs(part))))
    check("audio under the deleted line is silenced", loud < 1e-3, f"peak {loud:.4f}")
    links = note["links"]
    check("notes links still there after the edits", len(links) >= 5, f"{len(links)}")
    ans = c.data("POST", "/ask", {"question": "What did Tom say about the help articles?", "note_id": nid})
    check("Ask still answers, pointing at lines", bool(ans.get("answer")) and bool(ans.get("refs")),
          ans.get("answer", "")[:80])
    # Written down again from the audio: the deleted words must not come back.
    c.data("POST", f"/notes/{nid}/retranscribe", {})
    note = c.wait_note(nid, lambda n: n["status"] != "processing", timeout=300, every=0.5)
    raw = [s["text"] for s in note["segments"]]
    texts = whole_lines(note["segments"], script)
    check("re-transcribe: deleted line stays gone", all(p["text"] not in raw for p in parts))
    check("re-transcribe: no line twice", len(texts) == len(set(texts)))
    check("re-transcribe: the rest is all there", len(texts) == len(script["lines"]) - 1,
          f"{len(texts)} of {len(script['lines']) - 1}")
    check("re-transcribe: meeting ready again", note["status"] == "ready" and not note["error"], note["error"])


def check_restart(server: Server, script: dict, speed: float, how: str) -> None:
    print(f"2  {'quit' if how == 'quit' else 'kill -9'} in the middle of a meeting", flush=True)
    c = server.client
    cut_at = script["length_s"] * 0.45
    nid = record(c, cut_at, speed)
    if how == "quit":
        server.quit()
    else:
        server.kill9()
    # Where the meeting had really got to when Waffler went: later than cut_at
    # when the start, the quit or the computer was slow. Up to there it was said.
    clock = json.loads((server.run / "control" / "clock.json").read_text())
    gone_at = (time.time() - clock["t0"]) * clock["speed"]
    folder = server.run / "meetings" / "audio" / nid
    on_disk = sorted(p.name for p in folder.iterdir()) if folder.exists() else []
    check("audio is on disk after the app went", any(n.endswith((".flac", ".tail")) for n in on_disk),
          f"{len(on_disk)} files")
    server.start()
    note = c.wait_note(nid, lambda n: n["status"] == "ready", timeout=300)
    texts = whole_lines(note["segments"], script)
    by = said_index(script)
    # What was heard in the last few seconds before a kill may be lost (the
    # tail is saved every 5 s of the clock, so more of the meeting at --speed).
    expected = [line["text"] for line in script["lines"] if line["end_s"] < cut_at - 6 * speed]
    check("finished itself on the next start", note["status"] == "ready")
    if how == "quit":
        # Quitting stops the recording the normal way first: nothing is lost,
        # so there is nothing to warn about.
        check("no error after a normal quit", not note["error"], note["error"])
    else:
        check("says it was cut short", note["error"].startswith("Waffler closed while this was recording"),
              note["error"])
    check("no line twice", len(texts) == len(set(texts)), f"{len(texts)} lines")
    missing = [t for t in expected if t not in texts]
    check("lines said before the cut are kept", not missing,
          f"{len(missing)} of {len(expected)} missing" + "".join(f"; {t[:60]!r}" for t in missing))
    check("nothing after the cut was invented", all(by[t]["start_s"] < gone_at + 2 for t in texts if t in by))
    check("notes written", bool(note["summary"].strip()))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--speed", type=float, default=3.0, help="how much faster than real time the meeting plays")
    ap.add_argument("--run-dir", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--keep", action="store_true", help="keep the run folder")
    ap.add_argument("--no-ui", action="store_true")
    ap.add_argument("--only", choices=("meeting", "quit", "kill"), help="run one part (default: all)")
    ap.add_argument("--live", action="store_true", help="live words on throughout, with a stand-in as heavy as a decode")
    args = ap.parse_args()
    if args.live:
        os.environ["WAFFLER_E2E_LIVE"] = "1"              # the server's process reads it
    if sys.platform == "win32":                  # what the checks print, whatever the console's code page
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    run = Path(args.run_dir) if args.run_dir else Path(tempfile.mkdtemp(prefix="waffler-e2e-"))
    run.mkdir(parents=True, exist_ok=True)
    cache = Path(tempfile.gettempdir()) / "waffler-e2e-audio"
    script = make_audio.build(cache)
    shutil.copytree(cache, run / "audio", dirs_exist_ok=True)
    server = Server(run, args.port or free_port())
    print(f"run folder {run}, port {server.port}", flush=True)
    try:
        took = server.start()
        check("engine and page start", True, f"{took:.1f} s")
        if args.only in (None, "meeting"):
            nid = check_record_and_finish(server.client, script, args.speed)
            check_links(server.client, nid, script, run, not args.no_ui, args.speed)
            check_edit_delete(server.client, nid, script, run)
        for how in ("quit", "kill"):
            if args.only in (None, how):
                check_restart(server, script, args.speed, how)
    except Exception as e:  # noqa: BLE001
        check("the check ran to the end", False, f"{type(e).__name__}: {e}")
    finally:
        server.stop()
        if not args.keep and not args.run_dir:
            shutil.rmtree(run, ignore_errors=True)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

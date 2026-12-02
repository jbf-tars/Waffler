"""A made-up meeting as real audio, for the end-to-end check.

Three voices read a script: "Me" (the microphone track) and two others,
Priya and Tom (the computer-sound track). The two tracks are 16 kHz mono
16-bit WAV files of the same length, and `script.json` says exactly when each
line starts and ends on each track, so a check can tell whether a time in the
app really points at the words said then.

    python scripts/e2e/make_audio.py OUT_DIR

The voices are the computer's own: macOS `say`, or on Windows the speech
voices Windows comes with (System.Speech, written to files, never played).
Nothing is sent anywhere. The result is cached: a second run with the same
script and voices reuses the files.
"""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

RATE = 16000
WINDOWS = sys.platform == "win32"
# Priya and Tom share the computer-sound track, so they are two voices that
# sound unlike each other on both systems.
VOICES = ({"me": "Microsoft Zira Desktop", "priya": "Microsoft Hazel Desktop", "tom": "Microsoft David Desktop"}
          if WINDOWS else {"me": "Daniel", "priya": "Flo (English (UK))", "tom": "Fred"})
TRACK = {"me": "mic", "priya": "system", "tom": "system"}

SCRIPT = [
    ("me", "Morning both. Thanks for making time. I want to settle three things today: the launch date, the pricing page and the support plan."),
    ("priya", "Morning. That works for me. I have the latest numbers from the app store review team as well."),
    ("tom", "Morning. I can talk about support. We have most of the help articles drafted already."),
    ("me", "Great. Let's start with the launch date. The plan on paper is the fourteenth of March."),
    ("priya", "That is the risk. Last time the app store review took nine days, and we had one rejection on top."),
    ("tom", "If we get rejected again we lose another week, and the press release is already booked."),
    ("me", "So the fourteenth of March is too tight. Could we aim for the twenty eighth of March instead?"),
    ("priya", "The twenty eighth works for us. It gives two full weeks for review and one more for fixes."),
    ("tom", "Support is fine with the twenty eighth. It also gives my team time to finish the videos."),
    ("me", "Then we agree. The launch moves to the twenty eighth of March. I will tell marketing this afternoon."),
    ("priya", "Can you also ask them to move the press release? The agency needs about a week of notice."),
    ("me", "Yes, I will ask the agency to move the press release to the twenty sixth of March."),
    ("tom", "One question on the date. Are we launching in all regions at once, or the United Kingdom first?"),
    ("priya", "United Kingdom and Ireland first, then the rest of Europe a week later. That keeps support calm."),
    ("me", "Agreed. Two waves. United Kingdom and Ireland on the twenty eighth, Europe on the fourth of April."),
    ("tom", "Good. Now the pricing page. Who owns it? Last time nobody did, and it went live with the old prices."),
    ("priya", "I can own the pricing page. I will have a draft ready by the twenty first of March."),
    ("me", "Thank you Priya. Please send the draft to me and to finance, and we review it the same day."),
    ("priya", "Will do. The open question is the annual plan discount. We said twenty percent before."),
    ("tom", "Finance would like fifteen percent. They think twenty is too generous for the first year."),
    ("me", "Let's keep twenty percent for the first month after launch, then move to fifteen percent."),
    ("priya", "That is a nice compromise. It rewards early customers and finance gets what they want later."),
    ("me", "I will write that up for finance tomorrow morning, with the numbers for both cases."),
    ("tom", "Should the monthly price change too? It is nine pounds now, and the competitors charge twelve."),
    ("priya", "I would leave the monthly price at nine pounds for launch. We can look at it again in June."),
    ("me", "Agreed. Monthly stays at nine pounds. We review pricing again at the end of June."),
    ("tom", "Then support. I have twenty two help articles drafted, and eight still to write."),
    ("me", "Which ones are missing? Anything about billing should be ready before launch day."),
    ("tom", "Billing is done. The missing ones are about importing old meetings and about the calendar."),
    ("priya", "The calendar articles can wait. The calendar feature is off by default for the first release."),
    ("tom", "True. Then I will finish the import articles first, by the eighteenth of March."),
    ("me", "Good. And who answers the support inbox during launch week? Last time it was only you, Tom."),
    ("tom", "I would like two more people. Sam from sales offered to help, and maybe someone from product."),
    ("priya", "I can lend Alex from product for launch week. Alex knows the import flow very well."),
    ("me", "Perfect. Tom, Sam and Alex on support for launch week. Tom sets up the rota."),
    ("tom", "I will send the rota by Friday. We cover eight in the morning to eight in the evening."),
    ("priya", "Do we need weekend cover? The United Kingdom launch is on a Saturday this time."),
    ("me", "Good catch. Let's have one person on call on the Saturday and the Sunday, from ten to four."),
    ("tom", "I will take the Saturday myself. Sam said he could do the Sunday."),
    ("priya", "One more risk. The new sign in screen still has a bug on older iPhones."),
    ("me", "How bad is it? Can people still sign in at all, or does it fail completely?"),
    ("priya", "It fails on the iPhone eleven and older, about six percent of our users. The fix is in review."),
    ("tom", "Six percent is a lot of support tickets. I would rather we hold the launch than ship that bug."),
    ("me", "Agreed. The sign in fix is a launch blocker. If it is not merged by the twentieth, we talk again."),
    ("priya", "I will chase the engineers today and report back on Wednesday."),
    ("me", "Thanks. Is there anything else on the launch? Otherwise I will go through the actions."),
    ("tom", "Only the budget for the launch videos. The quote came back at four thousand pounds."),
    ("priya", "That is more than we planned. We had three thousand in the budget."),
    ("me", "Let's ask for a second quote before we decide. Tom, can you get one by next Tuesday?"),
    ("tom", "Yes, I know another studio. I will have a second quote by next Tuesday."),
    ("me", "Good. So the actions. I tell marketing about the twenty eighth and ask the agency to move the press release."),
    ("me", "I write up the annual discount for finance. Priya drafts the pricing page by the twenty first."),
    ("priya", "And I chase the sign in fix and report back on Wednesday."),
    ("tom", "I finish the import articles by the eighteenth, send the rota by Friday, and get a second video quote."),
    ("me", "That is everything. Thank you both. Let's meet again next Thursday at ten."),
    ("priya", "Thursday at ten works. Thanks everyone."),
    ("tom", "Thanks, see you Thursday."),
]

GAP_S = 0.7          # a pause between two people
SAME_GAP_S = 0.45    # a pause between two lines by one person


# Windows: one PowerShell for every line, reading them from a JSON file, each
# written by System.Speech straight to a 16 kHz mono 16-bit WAV.
_SAPI = """
$ProgressPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Speech
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,
  [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
foreach ($item in (Get-Content -Raw -Encoding UTF8 -LiteralPath '{items}' | ConvertFrom-Json)) {{
  $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
  $s.SelectVoice($item.voice)
  $s.SetOutputToWaveFile($item.out, $fmt)
  $s.Speak($item.text)
  $s.Dispose()
}}
"""


def _render(items: list[tuple[str, str, Path]]) -> None:
    """Each (voice, text, out) spoken into its WAV file."""
    if not WINDOWS:
        for voice, text, out in items:
            subprocess.run(["say", "-v", voice, "-o", str(out), "--data-format=LEI16@16000", text], check=True)
        return
    listing = items[0][2].with_name("items.json")
    listing.write_text(json.dumps([{"voice": v, "text": t, "out": str(o)} for v, t, o in items]),
                       encoding="utf-8")
    script = _SAPI.format(items=str(listing).replace("'", "''"))
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
                    base64.b64encode(script.encode("utf-16-le")).decode("ascii")], check=True)


def _say(out: Path) -> np.ndarray:
    """A spoken line from its file, trimmed to the voice."""
    audio, rate = sf.read(str(out), dtype="int16")
    assert rate == RATE, rate
    if audio.ndim > 1:
        audio = audio[:, 0]
    # Trim the voice's own silence at both ends so the times are tight.
    loud = np.nonzero(np.abs(audio.astype(np.int32)) > 300)[0]
    return audio[loud[0]:loud[-1] + 1] if len(loud) else audio


def build(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(json.dumps([SCRIPT, VOICES, GAP_S, SAME_GAP_S]).encode()).hexdigest()[:16]
    meta_path = out_dir / "script.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        if meta.get("digest") == digest and (out_dir / "mic.wav").exists() and (out_dir / "system.wav").exists():
            return meta
    with tempfile.TemporaryDirectory() as tmp:
        files = [Path(tmp) / f"{i}.wav" for i in range(len(SCRIPT))]
        _render([(VOICES[who], text, out) for (who, text), out in zip(SCRIPT, files)])
        pieces = [(who, text, _say(out)) for (who, text), out in zip(SCRIPT, files)]
    t = 1.0
    lines = []
    prev = None
    for who, text, audio in pieces:
        if prev is not None:
            t += SAME_GAP_S if prev == who else GAP_S
        dur = len(audio) / RATE
        lines.append({"who": who, "track": TRACK[who], "text": text, "start_s": round(t, 3),
                      "end_s": round(t + dur, 3)})
        t += dur
        prev = who
    total = int((t + 2.0) * RATE)
    tracks = {"mic": np.zeros(total, dtype=np.int16), "system": np.zeros(total, dtype=np.int16)}
    for line, (_, _, audio) in zip(lines, pieces):
        a = int(line["start_s"] * RATE)
        tracks[line["track"]][a:a + len(audio)] = audio
    for name, data in tracks.items():
        sf.write(str(out_dir / f"{name}.wav"), data, RATE, subtype="PCM_16")
    meta = {"digest": digest, "rate": RATE, "length_s": total / RATE, "lines": lines}
    meta_path.write_text(json.dumps(meta, indent=1))
    return meta


if __name__ == "__main__":
    m = build(Path(sys.argv[1]))
    print(f"{len(m['lines'])} lines, {m['length_s'] / 60:.1f} minutes")

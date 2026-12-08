# Accuracy benchmark

How accurate is Waffler on speech, not tones? This builds realistic spoken
test material on a Mac with the voices already installed, runs it through
Waffler's real on-device pipeline, and scores it against what was really said.

Nothing is downloaded and nothing is sent anywhere: the voices are macOS's own
(`say`), the speech model must already be on the computer, and the worker
blocks every network connection that is not to this computer.

## One run, start to finish

```sh
PY=/path/to/python-with-waffler-and-faster-whisper   # e.g. the offline venv
python scripts/bench/generate.py                      # audio + truth, ~5 min the first time, ~0.4 GB
$PY scripts/bench/run.py --python $PY                 # again until "left 0" (stops after --budget s)
python scripts/bench/score.py                         # -> <results>/scores.json
# the speaker code of another checkout, on exactly the same lines and audio:
$PY scripts/bench/replay.py speakers --repo ../other-checkout --results <results> --out <replay-dir>
python scripts/bench/score.py --results <replay-dir> --out <replay-dir>/scores.json
$PY scripts/bench/replay.py people --repo . --results <results> --out people.json \
    --learn clean --test phone,room_noise,speed_fast
python scripts/bench/report.py --scores <results>/scores.json --old <old-replay>/scores.json \
    --new <this-replay>/scores.json --people people.json \
    --experiment "LABEL=<experiment results>/scores.json" ... \
    --headline headline.md --fixes fixes.md --notes notes.md --out accuracy.md
```

The first report (December 2026, `~/waffler-work/reports/accuracy.md`) compared
one-app (`baf0e79`) with `806d10e`, ran `--experiment pack` on the clean, no
Vocabulary, long silence, quiet, office noise and phone meetings, `fallback` on
clean and phone, `words` on clean, and every `experiments.py` option on all 55
meetings. A full run is about 50 minutes of speech to text on an M5 (one
meeting at a time).

Folders: audio goes to `$WAFFLER_BENCH_AUDIO` (default `~/waffler-work/bench-audio`),
results next to it in `bench-results/<checkout>-full/`. Neither is in git.

The speech model: `--model DIR` (or `$WAFFLER_BENCH_MODEL`) is a faster-whisper
model folder; without it `run.py` looks for `small.en` in the Hugging Face cache
(read only). It is linked into the run's own data folder; the folder it comes
from is never written. With no model at all, `--backend script` uses a stand-in
that knows the words (everything else stays real).

## What is in the material (`content.py`, `generate.py`, `audio_fx.py`)

- Meetings of 2, 3, 4, 6 and 8 people (3 to 6 minutes each): turn-taking,
  short replies said over the other person, interruptions, overlaps, names,
  numbers, dates, money, product words, UK spellings. Two channels as Waffler
  records them: `mic` (Me, one voice) and `system` (everyone else, mixed).
- 15 dictation clips: a sentence to a two-minute ramble with pauses, names
  from the Vocabulary and not, lists, questions, "our" next to "Nour",
  "coffee" next to "Kofi", "zero" next to "Xero", a real "Thank you very
  much", and a clip of silence.
- Conditions: clean, office noise, music, quiet levels, clipped, a 2-5 minute
  silence inside the meeting, the microphone silent, the other side on a phone
  line, fast talkers, no headphones (echo), a Bluetooth headset, slow speech,
  and clean with an empty Vocabulary.
- `truth.json` beside each item: every line, who said it, when, on which
  channel. Seeded: the same files every time. Lines are spoken one at a time
  (`say` run in parallel once garbled a neural voice, so none is used now and
  `--jobs` stays 1); a rebuild from an empty cache gives byte-identical files.

## What runs (`worker.py`)

A meeting is recorded by Waffler's own engine (`Service` and `Recorder`): the
two channels are played in through the Recorder's `Source` interface 40 times
faster than real time (chunk cuts depend on the audio, not the clock), so the
real chunking, chunk files, transcriber, made-up-lines guard, Vocabulary hints
and corrections, echo filter, speaker labelling per chunk, regrouping and
counting at the end, and people recognition all run. The notes writer is
never called. Dictation goes through `WhisperTranscriber.transcribe_sync` and
the Vocabulary step `app.py` applies, with clean-up off. Each item runs in a
process of its own with its own data, meetings and home folders.

## What is measured (`score.py`, `textnorm.py`)

Word error rate (case, punctuation, numbers written either way, UK/US spelling
and fillers do not count), names and Vocabulary words, numbers, everyday words
turned into names, UK spellings kept, words where nobody spoke, made-up
phrases inside real lines, words lost near chunk cuts, Me/Them leakage,
who-said-what (words under the wrong person, time-based error, speakers found
against the real number), short replies kept, what the guard and the echo
filter removed and whether it was real, what the Vocabulary's corrections
fixed or broke, punctuation (dictation), time and memory.

## Trying a fix before writing it (`experiments.py`, `run.py --experiment`)

Proposed fixes can be measured on the same audio without changing `src/`:

- `experiments.py` writes every chunk down again from the model's own raw
  segments (kept by the run), through the checkout's clean_segments,
  Vocabulary, drop_echo, label_chunk and settle, with one change swapped in
  (`--guard reanchor`, `--echo short`, `--speakers quiet|halves[:B]|apart:X`).
  With no option it reproduces the run exactly (it prints how many lines match).
- `run.py --experiment pack|words|fallback` re-runs the model with a change
  made at run time in the worker's own process (only voiced audio sent;
  word times and lines split at pauses; Whisper's temperature fallback).

Score the output folder with `score.py --results DIR` and pass it to
`report.py --experiment LABEL=DIR/scores.json`.

## The quick check

`tests/test_bench.py` checks the scorer and runs a 20-second version end to
end (stand-in speech to text unless `WAFFLER_BENCH_MODEL` is set).

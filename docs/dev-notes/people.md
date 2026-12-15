# Knowing who is speaking: people Waffler recognises and remembers

Branch `people-learn`. What the meetings engine now does, and the small
data/API contract the existing Meetings page needs to show it. No screen is
redesigned here: the page change should be drawn and shown to the owner as
a picture first.

## What happens in a meeting

1. **Voices are told apart** on the call side ("Them") chunk by chunk and
   again when the meeting ends (`src/meetings/speakers.py`,
   `src/meetings/diarize.py`). The number of voices is now counted (Ward
   cuts and an information criterion) instead of joining voices "while they
   are more alike than not", which merged most people on big calls.
2. **Known voices are recognised** when the meeting ends
   (`src/meetings/people_memory.py` `recognise`): every unnamed speaker is
   scored against the people Waffler knows by voice. The score becomes
   odds through the voiceprint kind's calibration; the calendar is a prior
   (invited people likelier, others much less); "someone not known" is
   always possible; one person per speaker.
   * **confident** -> the name is applied and the speaker is marked
     `recognised` (not yet confirmed);
   * **unsure** -> a suggestion ("Speaker 2 may be Sarah"), shown with the
     existing hint UI;
   * otherwise nothing: "Speaker 2" beats a wrong name.
3. **The owner anchors it**: the owner's own voice is learned from their
   microphone ("Me"). A call-side voice that sounds most like the owner is
   never given someone else's name; when others are found in the room
   (speakers.py `_find_room`, when the meeting ends), the microphone voice
   that sounds like the owner is "Me", and a voice that sounds like the
   owner is never counted as another person there.
4. **The notes say what is a guess**: an open suggestion reads
   "Speaker 2 (maybe Sarah)" to the notes' writer, which keeps it so
   ("Speaker 2 (maybe Sarah) to send the contract"); recognised and
   confirmed names are used plainly ("Sarah to send the contract"). When
   the person settles the name, the notes follow.

## Learning (only from what the person confirms)

| The person ...                         | Waffler learns                                                        |
|----------------------------------------|-----------------------------------------------------------------------|
| types a name for a speaker             | a person (made if new; address from the invite) with this meeting's voice sample |
| ticks a suggestion ("Use this name")   | the same (it is a rename)                                             |
| confirms a recognised name             | the voice sample (recognised names teach nothing until confirmed)     |
| renames a recognised speaker           | the right person learns; the wrong one's look-alike bar rises         |
| says "No" to a suggestion              | that person's look-alike bar rises above this voice                    |
| takes a name off                       | the sample from that speaker goes; the old person's bar rises          |
| moves a line to another speaker        | the line is pinned; lines of the same voice follow; samples retaken    |
| opens "earlier meetings" for a person  | a list of past speakers that sound like them; each is named only when picked |

Prints are the weighted average of a person's samples (one per confirmed
meeting, the last 40), with samples that disagree with the rest left out.

## The voiceprint in use

| backend    | what it is                                       | across meetings                    |
|------------|--------------------------------------------------|------------------------------------|
| `spectral` | built-in measurement, numpy only (the fallback)  | never names, never offers (measured: nearly uninformative) |
| `model-…`  | WeSpeaker ResNet34-LM, when its file is present  | names when confident, offers when unsure |

`GET /app` -> `voices`: `{"backend": "spectral"|"model", "engine":
"onnxruntime"|"numpy"|"", "model_present": bool, "model_file": str, "kind":
str, "problem": str}`.

## Data the page gets

### A meeting (`GET /notes/<id>`): each entry of `speakers`

Existing fields unchanged (`id`, `label`, `name`, `me`, `side`, `hints`);
new ones:

```json
{"id": "s2", "label": "Sarah", "name": "Sarah", "me": false, "side": "system",
 "hints": [],
 "recognised": true,      // Waffler named it from the voice; not yet confirmed
 "confirmed": false,      // the person typed or confirmed the name
 "person_id": "3f9c..."}  // the known person, when the speaker has a name
```

An unnamed speaker's voice suggestion uses the existing hint shape:
`{"name": "Sarah", "why": "voice", "evidence": "Sounds like Sarah (heard in
3 earlier meetings).", "segment_id": ""}`. One person heard as two voices in
the same meeting: after naming one, the other gets the same hint with
"Sounds like Sarah, named in this meeting." (taking it joins the two).

### Calls

| call | body | answer |
|------|------|--------|
| `POST /notes/<id>/speakers` | `{speaker_id, name}` | rename (existing); teaches the voice |
| `POST /notes/<id>/speakers` | `{speaker_id, name, dismiss: true}` | "No" (existing); raises the look-alike bar |
| `POST /notes/<id>/speakers` | `{speaker_id, confirm: true}` | **new**: a recognised name is right |
| `POST /notes/<id>/segments/<line id>/speaker` | `{speaker_id}` (an id, or `"new"`) | **new**: move a line; the meeting plus `moved: [line ids]` |
| `GET /known-people` | | **new**: `[{id, name, emails, me, voice, meetings, voice_meetings, seconds, recognised, last_heard, created_at, updated_at}]`, the owner first; never a voiceprint |
| `PATCH /known-people/<id>` | `{name?, emails?}` | rename / addresses (past meetings keep their names) |
| `POST /known-people/<id>/merge` | `{into}` | two entries are one person |
| `DELETE /known-people/<id>` | | forget them: their voice everywhere (below) |
| `GET /known-people/<id>/past-meetings` | | `{matches: [{note_id, title, created_at, speaker_id, label, seconds, chance, likely}]}` |
| `POST /known-people/<id>/past-meetings` | `{items: [{note_id, speaker_id}]}` | names the picked ones: `{named, matches}` |
| `PUT /settings` | `{recognise_voices: true}` | learning and recognising on (**off by default**); turning it on fetches the voice model if it is not here, turning it off stops a fetch (`voice_download.py`) |
| `GET /app` | | `voices`: which voiceprint is in use, and `download`: `{state: not_downloaded\|downloading\|ready\|failed, percent, bytes_done, bytes_total, size_mb, error}` |

Errors: 404 for a speaker, line or person that is gone; 400 with a sentence
for a speaker on the other side of the call, an empty name, or no meetings
chosen.

### Suggested page changes (to draw first, not built)

* A recognised name: the speaker's label as now, with a small "recognised"
  mark and two links, "Right" (`confirm`) and "Change" (the existing name
  field).
* A suggestion: the existing "Speaker 2 may be Sarah. Use this name / No".
* A transcript line: "Move to..." in its menu (speakers of that side, and
  "New speaker").
* A People list (from `GET /known-people`): rename, addresses, merge,
  "Forget this person", and "Find in earlier meetings" (the past-meetings
  list with a tick per row).

## Privacy

* Everything is in the meetings database on this computer
  (`people_known`, `people_samples`, `people_lookalikes`, `people_prints`,
  `speaker_people`, `owner_samples`, `speaker_pins`). A voiceprint cannot be
  turned back into speech; no audio is kept for it.
* Nothing of it is synced. A recognised name is a speaker's name like any
  other (it travels with the note when sync is on, as names the person
  types already do); the "recognised" mark, the people, the prints and the
  samples stay here.
* Deleting a meeting deletes what was learned from it; the prints are made
  again from what is left. "Delete all my data" forgets everyone.
* **Forget this person** removes the person, every sample, look-alike and
  link, the voice measurements of the speakers they were in every meeting
  (`speaker_lines`, `speaker_voices`), the older name-keyed prints
  (`known_voices`) and the suggestions of their name; names Waffler gave by
  itself are taken off; names the person typed stay (they are the
  meeting's words).
* The setting `recognise_voices` is **off by default** (the owner's choice,
  10 Dec 2026: voiceprints of other people count as biometric data in some
  places, security review S2-10). Off, nothing is learned or recognised and
  meetings are measured with the built-in measurement, exactly as before the
  model existed. Settings says: "Waffler remembers the voices of people you
  name, on this computer only. You can forget any of them below."

### Sync shape (designed, not wired)

`people_memory.export_rows(store, with_prints=False)` gives
`[{id, name, emails, me, updated_at}]` and, only with a separate setting the
person turns on (`with_prints`), `prints: [{kind, vec, meetings, seconds}]`.
`take_rows` merges names and addresses, newer `updated_at` wins. To wire it:
a `people` kind beside `notes`/`folders`/`templates` in `store.export_changes`
/ `import_changes` and `sync.KINDS`; forgotten people need tombstones (an
`id` with `deleted`) so other devices forget too; prints arriving from
another device should be kept as a sample of their own (never replacing
this computer's samples) and only of the same `kind`. Samples (which name
meetings and speakers) never travel.

## The voice model (done, 10-11 Dec 2026)

* The file: WeSpeaker ResNet34-LM, `voxceleb_resnet34_LM.onnx`, commit
  `f0c48c298fd835726c27956a5d617bad7115627e` of
  huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM, 26,530,309 bytes,
  SHA-256 `7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068`
  (pinned in `voices.py` and `scripts/fetch_voice_model.py`; a test checks
  they agree). CC BY 4.0, credited in THIRD-PARTY-NOTICES.txt and in a notice
  written beside the file.
* Not in the app: `src/meetings/voice_download.py` fetches it the first time
  the person turns on "Recognise people by voice" (and at start, if it is on
  and the file is missing), checks size and SHA-256, and puts it in
  `<data>/models/voice/`. Settings shows its size first ("27 MB, once") and
  the fetch's progress.
* A meeting keeps one measure from start to end; a new meeting uses the
  model only while the setting is on (`speakers.embedder`).
* The model's own settings, measured: counted in 12 directions at
  `diarize.MODEL_PENALTY` 1.5; every frame above the line's background
  (`voices.MODEL_NOISE_MARGIN_DB` 0); no change-of-voice search (tried: it
  made the count worse).
* Calibration: `src/meetings/voice_calibration.json`, written by
  `scripts/eval_people.py calibrate DEV DEV_HARD --embedder model:PATH
  --suggest 0.9 --floor 0.975 --floor-why ... --write
  src/meetings/voice_calibration.json`; read only for the pinned model, never
  from the data folder. `floor` is the lowest score that may name anyone.
  Figures: /Users/james/waffler-work/reports/voice-model.md.

To measure again: `python scripts/eval_speakers.py make DIR --split dev|test
[--hard]`, then `eval_speakers.py run|room DIR --embedder model:PATH --cache
FILE`, `eval_people.py run DIR --embedder model:PATH`, and
`scripts/bench/replay.py speakers|people|room ... --embedder model:PATH`.

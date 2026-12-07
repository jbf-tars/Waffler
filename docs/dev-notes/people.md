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
   never given someone else's name; with the room split, the microphone
   voice that sounds like the owner is "Me".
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
| `PUT /settings` | `{recognise_voices: false}` | learning and recognising off (on by default) |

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
* The setting `recognise_voices` turns all learning and recognising off.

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

## Switching it on

1. Owner says yes to the model download.
2. `python scripts/fetch_voice_model.py --first-fetch` (prints the SHA-256),
   pin the digest in `scripts/fetch_voice_model.py` (`EXPECTED_SHA256`) and
   `src/meetings/voices.py` (`MODEL_SHA256`), and `REVISION` to the commit.
3. `python scripts/fetch_voice_model.py --check` -> `backend model`.
4. Calibrate on the synthetic dev sets and keep it beside the model:
   `python scripts/eval_speakers.py make DIR --split dev` then
   `python scripts/eval_people.py calibrate DIR --embedder model --write <models>/voice/voxceleb_resnet34_LM.calibration.json`;
   check `python scripts/eval_people.py run TESTDIR --embedder model`
   (false_name_rate must stay 0) and `scripts/eval_speakers.py run/room`.
5. Add the model's licence to `scripts/third_party_notices.py` `DOWNLOADS`
   (text: `python scripts/fetch_voice_model.py --notice`) and regenerate
   THIRD-PARTY-NOTICES.txt.
6. For the app: decide whether the model ships in the bundle or is fetched
   on first use from Settings (as the speech models are); nothing else in
   the code changes (it runs with numpy alone, `onnx_lite.py`).

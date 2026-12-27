# What Waffler is for

Read this before deciding what a change should do. How it should look and speak is in
[DESIGN.md](DESIGN.md); what it must protect is in [SECURITY.md](SECURITY.md). Each rule names the
code or test that holds it. If a rule here and the code disagree, say so in the pull request rather
than picking one quietly.

## Who it is for

People on a Mac or Windows PC who would rather talk than type, and who want a record of their
meetings. They need not be technical: setup starts with one choice (on this computer, or your own key)
and explains the rest (`tests/test_setup_screens.py`, `tests/test_setup_free_way.py`).

## What it promises

- **Free is a whole product.** Dictation, meetings and notes work with no key, no account and,
  once the models are downloaded, no internet (`src/local_stt.py`, `src/local_llm.py`,
  `tests/test_free_meetings.py`). A person's own key, or Waffler Plus, is a choice.
- **Words are not lost.** A recording that could not be turned into text is kept as a "Not sent"
  card with Try again (`src/unsent.py`). A take is written to disk as it is spoken, while Recent
  recordings is on, so a crash can be recovered from (`src/take_spool.py`). A meeting's audio
  outlives a crash or a full disk (`tests/test_meetings_kill9.py`, `tests/test_meetings_disk_trouble.py`).
- **The words are the person's.** The clean-up tidies; it never answers, adds or drops a sentence.
  If it tries, the words as said are used (`tests/test_trust_cleanup_never_answers.py`). It keeps
  the language that was spoken.
- **Nothing is made up.** Silence gives no words, and a stretch of a meeting with no voice in it is
  not sent to be written down (`tests/test_meetings_voiced_only.py`,
  `tests/test_meetings_invented_lines.py`).
- **It says what is true.** A meeting with no words, a dead microphone or a missing stretch is said
  plainly and at once (`tests/test_meetings_truthful_states.py`). A guessed name is shown as a guess.
- **Deleting means deleting.** A deleted meeting leaves only an empty marker, so that other devices
  delete it too (`src/meetings/store.py`, `tests/test_meetings_delete_purge.py`).

## What it won't do

- Collect telemetry, or load anything from the network just to draw its window
  (`tests/test_ui_no_remote_assets.py`).
- Require an account. An account keeps meeting text in step between devices; recordings and
  dictations are not kept in it.
- Send a message for someone. Loose Ends drafts a message but never sends it
  (`src/loose_ends_app.py`); the "you're being recorded" note follows a click (`src/meeting_notice.py`).
- Start recording a call by itself. It offers, and an offer left alone changes nothing
  (`src/meeting_assist.py`).
- Let a connected AI app rewrite or delete a meeting (`src/claude_connector.py`).
- Change what it only noticed. Vocabulary suggestions wait for a tap (`src/vocab_review.py`), and
  a microphone set too low gets a tip, never a new volume (`src/quiet_mic.py`).
- Put a GPL program in its installers (`src/audio_decoder_pack.py`, [licensing](THIRD-PARTY-LICENSING.md)).

## How trade-offs are settled

1. **Keeping words comes before everything on screen.** Processing starts before the overlay is
   touched, and a failed usage or history write never costs a dictation
   (`tests/test_overlay_ipc_bounded.py`, `tests/test_bookkeeping_never_fails_dictation.py`).
2. **An untidied paste beats a silent deletion.** When unsure, keep the word. A
   dictation that may have lost some is marked in the Journal (`src/quality.py`).
3. **Keeping and pasting are separate decisions.** Starting another dictation never discards the
   last one; only an explicit cancel does (`src/pipeline_policy.py`). If the person has moved to
   another app, nothing is typed there (`tests/test_trust_paste_follows_the_app.py`).
4. **A choice to stay on this computer is kept.** If the local model fails, the person is told; the
   work is never passed to a cloud service (`tests/test_local_stt.py`, `src/local_llm.py`). The other
   way round is fine: when a provider cannot be reached, a downloaded speech model may step in
   (`tests/test_trust_offline.py`).
5. **The person's delete and retention choices beat recovery.** With Recent recordings off, nothing
   is spooled to disk, even though a crash then loses the take (`src/take_spool.py`).
6. **Flag, don't block.** A doubtful dictation is pasted and marked, not held back for review
   (`src/quality.py`).
7. **Speed comes from doing work earlier, not from skipping checks.** Waffler connects while the
   person is still speaking (`src/provider_link.py`). Every step that can hang has a deadline and
   can be cancelled (`src/pipeline_watchdog.py`).
8. **Features that read more start off.** Transforms, Command mode, the email signature and voice
   recognition are off until switched on.

## Changing the clean-up prompt

`prompts/normal.txt` carries fixes for real failures. Run the prompt corpus described in
[CONTRIBUTING.md](../CONTRIBUTING.md#running-tests); it uses real keys and costs money, so ask first.
Prefer plain code to a prompt line where code can do it, as the styles do (`src/style_post.py`).

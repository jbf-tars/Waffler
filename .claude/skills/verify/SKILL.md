---
name: verify
description: "Check a change to the Waffler desktop app by running it and trying to break it: dictation, meetings, the window, the pills, settings, builds. Use before saying a change works, committing or shipping. Not for docs-only edits or the iPhone app."
user-invocable: true
---

Run everything from the root of the checkout you changed.

## Never

- Never quit, kill or restart the installed Waffler, and never read or write `~/.waffler-hosted`. The user relies on it all day.
- Never run a plain `python app.py` while Waffler is open: a second copy listens for the same hotkeys. Use the ways below.
- Never run the live scripts (`auto_test_corpus.py`, `test_e2e_real.py`, `test_model_bakeoff.py`) without asking: they spend money on real keys.

## 1. Run the checks

`.claude/skills/verify/verify.sh MODE` runs its checks side by side in throwaway folders. Run it in the background.

| Changed | MODE |
|---|---|
| Halfway through, want a fast answer | `quick`: the app loads, no undefined names, docs agree |
| Anything but meetings | `tests`: quick, plus the whole offline suite |
| `src/meetings*`, `ui/meetings*`, recording, sync, or before a release | `all`: tests, plus a real six-minute meeting recorded, edited, quit and killed halfway |

`meetings` runs the meeting checks without the suite. Exit 3 means the Mac slept during the run: the results mean nothing either way, so ask for the lid to be opened and run it again.

## 2. Look at what you changed

Passing tests do not show that it looks or feels right. Pick what fits, then open the pictures and look at them.

- **The window** (`ui/`): `node scripts/account_plus_pictures.cjs OUT_DIR`, `node scripts/loose_ends_pictures.cjs OUT_DIR`, or `scripts/preflight_views.py` then `scripts/preflight_pictures.cjs`. For another screen, copy the closest one to a temporary folder and change the made-up data. Check light and dark.
- **Meetings page**: the pictures are in `meeting/shots` in the folder that `verify.sh` prints.
- **The pills**: `scripts/drive_overlay.py`. They appear on the user's screen for a few seconds, so say so first.
- **Packaging** (`*.spec`, `build_mac.sh`, requirements): build, then `scripts/check_built_app.py dist/Waffler.app`.

## 3. Try to break it

Write down three ways this change could fail for someone, then try each. Good ones for Waffler: silence or one word, a 20-minute take, the network going mid-request, the microphone unplugged, quitting halfway, the same thing twice, no key set, an old settings file, Windows.

If you fixed a bug, show that the new test fails without the fix.

## 4. Report

Say what you ran, what it showed, and what you could not check. Real microphone, hotkeys, pasting into other apps, permissions and Windows are never covered here: name the ones this change touches and give the user the shortest way to try them. If something failed, give the error. Never call a failure flaky without running it again and finding out why.

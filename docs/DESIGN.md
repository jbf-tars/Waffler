# How Waffler looks, behaves and speaks

Read this before changing anything a person sees. What the product promises is in
[PRODUCT.md](PRODUCT.md). Many of these rules are held by tests that read the files in `ui/`.

## The window

- Three pages: Home, Meetings and Settings. They are one app: the Meetings page is a built app in a
  frame, dressed in the window's own tokens (`tests/test_one_look.py`). Its source is in another
  repository, so read `ui/meetings-app/README.md` before touching it.
- Colours, type, spacing, corners, shadows and motion come from `ui/tokens.css`; shared parts are in
  `ui/components.css`. Add a token rather than a one-off colour, and add it to the list in
  `ui/meetings.js` too.
- Gold is a fill or a light, not text on a light background; `--accent-ink` is the one exception.
  `--muted` is the lightest colour for text anyone has to read. Weights are 400 and 500.
- Hover changes colour, never position. Nothing animates while Waffler is idle, and Reduce Motion is
  respected (`tests/test_idle_motion.py`).
- Decisions the window makes (labels, states, which sentence to show) go in `ui/logic.js` as plain
  functions, so they can be tested without opening it (`tests/test_ui_logic.py`).

## Light and dark

Light is the default, with Dark and System beside it. The choice lives in `settings.json` and must
survive a restart without a flash of the wrong colour (`src/theme.py`, `tests/test_theme_startup.py`).
Check every visual change in both. Control edges reach 3:1 in both themes
(`tests/test_ui_a11y_review.py`).

## The pill

Every message over other apps is one small dark capsule, described in `src/pill.py`.

- One line, six words at most, and at most one button. It never takes the keyboard from the app the
  person is using (`tests/test_pill_table.py`, `tests/test_toast_protocol.py`).
- Five kinds: Done (goes after two seconds), Working, Your call, Problem and Tip. "Your call" never
  acts by itself: left alone, nothing changes.
- The full sentence is kept as the pill's description for VoiceOver.
- It says "Saved" or "Copied" only when that has happened (`tests/test_pill_keeps_words.py`).
- Every message asks the governor first (`src/notifier.py`, `tests/test_toast_governor.py`). Tips wait
  for a quiet moment, never cover another message, and stop once closed twice. Errors never wait
  behind a tip.

## Settings

- Say what a setting does in one short line. Longer detail goes behind a disclosure such as
  "How it works" or "Advanced", not away (`tests/test_keys_page.py`).
- A switch shows the real state. If a save is refused it goes back, and "start at sign-in" is read
  from the system each time (`src/login_item.py`).
- A missing or odd value in `settings.json` means the default, never an error
  (`tests/test_feedback_ui.py`).
- Every shortcut is on one page with one set of rules, and a refused one says why
  (`src/action_hotkeys.py`, `src/shortcut_settings.py`).
- Deleting in bulk asks first, and names what goes and what stays. Deleting one Journal entry offers
  Undo instead (`tests/test_privacy_data.py`, `tests/test_history_delete_redo.py`).
- Privacy wording follows the way in use: this computer, your own key, or Waffler Plus. Change the
  sentence whenever you change where something goes (`tests/test_privacy_ways.py`).

## Words

- Plain sentences in sentence case. No em dashes, no jargon. Say what a permission does rather than
  its system name in setup (`tests/test_setup_screens.py`).
- An error says what happened and what to do next. Raw errors go to the log, never the screen. Put
  the sentence in `src/user_messages.py` (`tests/test_plain_error_messages.py`).
- Blame the right thing: a full disk is not a bad connection, nor an unreachable service a bad key.
- Say only what has been checked: no unverified claims about price, speed or a provider's terms
  (`test_only_verified_claims` in `tests/test_setup_screens.py`).
- Dictated history is "the Journal", and one take is "a dictation" (`tests/test_ui_polish_pass.py`).

## Everyone can use it

Dialogs take, hold and return the focus; progress and search results are announced; buttons have
names; the window reflows at 200% zoom (`tests/test_ui_a11y_review.py`). Right-to-left text finds its
own direction (`tests/test_ui_polish_pass.py`).

## Mac and Windows

- Same behaviour, each computer's own words: menu bar and tray, Cmd and Ctrl. Windows never mentions
  Accessibility (`platformText` in `ui/logic.js`, `tests/test_ui_polish_pass.py`).
- Both overlays draw the pill from the same numbers in `src/pill.py`
  (`tests/test_working_pill.py`, `tests/test_toast_protocol.py`).
- Where the systems differ, say so instead of pretending. A Mac can usually confirm a paste and
  give the clipboard back; Windows cannot, so the words stay on the clipboard. Calendars are Mac only.
- Offer only keys the platform's listener accepts (`src/hotkey_rules.py`).
- CI runs the tests on both. Passing tests do not show how it looks: follow the project's
  [verify skill](../.claude/skills/verify/SKILL.md) and look at the pictures.

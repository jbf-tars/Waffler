# Threat model

This is for people changing or reviewing Waffler's code. To report a vulnerability, and for what is
stored and where, see the [security policy](../SECURITY.md), which this does not repeat. It describes
the intended design. If the code falls short of it, report that privately as the policy asks; do not
write it in an issue, a pull request or this file.

## What matters most

- What people say: recordings, transcripts, notes, and the text around their cursor.
- Secrets: provider keys, the account session, and private connector links.
- What Waffler can do on the computer: listen, watch for its hotkeys, paste, and update itself.
- The words themselves, which must not be lost or silently changed ([PRODUCT.md](PRODUCT.md)).

## What is trusted

- The person at the computer, and their operating system.
- The provider the person chose, with the text and audio needed for the job and nothing more.
- The Waffler service, only for someone signed in, and only for what they use it for.
- Waffler's own GitHub releases, as the one source of updates.

## What is not trusted

Dictated and selected text, transcripts, imported files, a model's answer, what a
server sends back, and anything the window's page asks for. Treat each as data.

## The boundaries

| Boundary | The rule | Held by |
|---|---|---|
| Page to Python | Only the methods named by hand in the allow-list can be called | `src/bridge_gate.py`, `tests/test_bridge_gate.py` |
| Network to page | The window runs and loads only its own files | `tests/test_csp.py`, `tests/test_ui_no_remote_assets.py` |
| Release to computer | An update comes only from Waffler's releases and must match the published digest; on a Mac it must also carry Waffler's signature. No digest, no install | `src/updater.py`, `tests/test_update_download_pinned.py`, `tests/test_data_folder_private.py` |
| Downloads to computer | Models and helper programs are pinned by size and SHA-256, and checked before use | `src/local_stt.py`, `tests/test_audio_decoder_pack.py`, `tests/test_security_round2.py` |
| Model to document | An answer is checked before it replaces text. In a terminal, a Transform or Command result of several lines is copied, never pasted | `src/transforms.py`, `tests/test_terminal_paste_text.py` |
| Clipboard to app | Waffler pastes only its own words, and asks the system to keep them out of clipboard history and sync | `tests/test_trust2_paste_security.py`, `tests/test_trust_clipboard_private.py` |
| AI app to meetings | It can read, file and import; it cannot rewrite or delete. Dictations can be switched off separately | `src/claude_connector.py`, `tests/test_claude_connector.py` |
| Service to computer | HTTPS only, and synced rows are checked before they are applied | `tests/test_account.py`, `tests/test_account_sync.py` |
| Computer to account | Meeting text, never recordings. Words from a meeting still being recorded go only when the account has a connector to read them | `src/meetings/live_push.py`, `tests/test_live_push.py` |
| Words to logs | Logs carry counts and names of errors, not what was said | `src/log_util.py`, `tests/test_no_words_in_the_log.py`, `tests/test_logs_bundle.py` |

## Rules for a change

- The bridge's allow-list is written by hand on purpose. Add a method only when the window needs it,
  and check what it is given: the page is not trusted (`src/bridge_gate.py`).
- A new file holding personal data must be covered by Delete all my data, left out of the logs zip,
  and described in Settings, Privacy and data (`src/privacy_data.py`).
- Read text around the cursor or selection only for a feature the person turned on or just used, and
  never from a password field (`src/text_context.py`).
- Fail closed for updates, downloads and log privacy. When it is a dictation that is in doubt, keep
  the words.
- Never read the clipboard on a timer (`tests/test_no_clipboard_polling.py`).
- Anything that reads free text must not stall on hostile input (`tests/test_hostile_input_timing.py`).
- Tests use a temporary data folder and made-up data, never real keys or recordings
  (`tests/test_data_dir_isolation.py`).
- Workflow actions are pinned to a commit, and the test workflow can only read the repository
  (`.github/workflows/ci.yml`).

## Deliberate, so not a finding by itself

- **Not sandboxed on a Mac.** A sandboxed app cannot see a system-wide hotkey (`entitlements.plist`).
- **A system-wide keyboard listener.** It acts on the chosen shortcuts and does not record typing.
- **The microphone stays ready**, and a dictation includes the half-second before the key, so the
  first word is not clipped. Settings says so (`tests/test_privacy_data.py`).
- **`'unsafe-eval'` in the main window's policy.** pywebview needs it; remote and inline scripts are
  still refused (`tests/test_csp.py`).
- **Local listeners.** The Windows writing model answers on this computer only and needs a random key
  (`src/local_llm_server.py`); the Granola sign-in listener takes one call (`src/meetings/granola_import.py`).
- **Exports belong to the person.** Delete all my data leaves files they saved to their Desktop.

An exception covers only what it says; anything wider needs its own reason.

## Outside what this code can protect

- Someone with administrator control of the computer.
- How a provider, or an AI app the person connected, handles what it was given.
- The account service's own code, which is not in this repository.

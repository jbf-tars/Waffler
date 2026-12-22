"""Meetings, as the rest of Waffler sees them.

One object in front of the engine in src/meetings (recorder, store,
transcription, notes). The engine is made on first use, so opening Waffler
costs nothing until someone records or opens the Meetings page.

Tap the hotkey twice: `toggle()` starts a recording, or finishes the one
running. Dictation is untouched and still works while a meeting records.

Signed in to an account (src/account.py), the meetings sync with it: soon
after a meeting's notes are written, when Waffler opens, and every couple of
minutes. The engine's own sync does the work (its sync_soon and
start_auto_sync); `_account_round` is what it runs. Sync is always on a
thread of its own, so a recording or a dictation never waits on it, and a
round that fails is logged in a word and tried again at the next one.

In a team (src/meetings/team_space.py), each round is two: the person's own
space as always, then the team's, with cursors of its own. What the team is
is asked of the service every few minutes (TEAM_EVERY_S) and whenever the
person changes it in Settings, Account. When the service says the person is
no longer in the team, the team's copy on this computer is forgotten.
"""
from __future__ import annotations

import importlib
import os
import sys
import threading
import time
import weakref

_KEY_NAMES = ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
TOGGLE_GAP_S = 1.5        # a second toggle sooner than this is the same gesture again
SYNC_EVERY_S = 120.0      # signed in: how often the meetings sync with the account
ACCOUNT_CURSORS = "account_sync_cursors"      # the engine's settings: how far sync has got, per account
ACCOUNT_LAST_SYNCED = "account_last_synced"   # ... and when it last went through
SYNC_BUSY = "A sync is still running. Try again in a moment."
WATCH_EVERY_S = 1.5                           # how often a meeting being worked on is looked at
MEETING_RECORDING = "a meeting is being recorded"      # busy(): why an update or restart waits
MEETING_WRITING = "a meeting is being written up"
SHUTDOWN_SAVE_S = 10.0                        # quitting: how long stopping a meeting (its last audio to disk) may take
TEAM_EVERY_S = 300.0                          # how often the service is asked what the person's team is
NOT_IN_TEAM = "You are not in a team."
MOVE_BUSY = "Wait until this meeting is finished, then move it."
NOT_THEIRS = "Only the person who added this meeting, or the team's owner, can delete it."


def _account():
    try:
        from src import account
    except ImportError:
        import account
    return account


def _engine(name: str):
    """A module of the meetings engine, the same copy the Service came from."""
    try:
        return importlib.import_module(f"src.meetings.{name}")
    except ImportError:
        return importlib.import_module(f"meetings.{name}")


def _share_waffler_keys() -> None:
    """Keys are entered once, in Waffler. The engine reads them from the
    environment, so copy in any that are not there yet. Never logged."""
    try:
        from src.data_paths import data_file
    except ImportError:
        from data_paths import data_file
    env = data_file(".env")
    try:
        lines = env.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        name, sep, value = line.strip().partition("=")
        name, value = name.strip(), value.strip().strip('"').strip("'")
        if sep and name in _KEY_NAMES and value and not value.lower().startswith("your_") \
                and not os.environ.get(name):
            os.environ[name] = value


def dictations_material(history: list, question: str, limit_chars: int = 16000) -> str:
    """The person's dictations as material for Ask: those that share a word
    with the question first, then the most recent, newest first, up to a size
    a model reads comfortably. Entries that were never sent, and transforms
    and commands, are left out. Returns "" when there is nothing to give."""
    import re
    items = [h for h in (history or []) if isinstance(h, dict) and not h.get("failed")
             and h.get("kind") not in ("transform", "command")]

    def text_of(h):
        return str(h.get("edited_text") or h.get("styled") or h.get("text") or "").strip()
    words = set(re.findall(r"[a-z0-9']{4,}", (question or "").lower()))
    recent = sorted(items, key=lambda h: str(h.get("timestamp") or ""), reverse=True)
    hits = [h for h in recent if words and any(w in text_of(h).lower() for w in words)]
    chosen, seen, used = [], set(), 0
    for h in hits[:60] + recent[:80]:
        body = text_of(h)
        key = h.get("id") or (h.get("timestamp"), body[:40])
        if key in seen or not body:
            continue
        where = f" in {h.get('app')}" if h.get("app") else ""
        line = f"- {str(h.get('timestamp') or '')[:16].replace('T', ' ')}{where}: {body}"
        if used + len(line) > limit_chars:
            break
        seen.add(key)
        chosen.append(line)
        used += len(line)
    if not chosen:
        return ""
    return ("## Dictations (things the owner said and had typed, newest first)\n"
            + "\n".join(chosen))


MIC_LOOK_S = 1.0                # how often a recording's microphone is looked at (hearing.GAP_S is the longest gap)


ONLY_OTHERS_S = 60.0            # the others spoke at least this long before a voice that is missing is worth saying


class NotTheirs(ValueError):
    """A team's meeting that someone else added: not this person's to delete."""


class MeetingsController:
    _live_loops = weakref.WeakSet()        # what ends each controller's live loops (the tests end them)

    def __init__(self, log=lambda msg: None, on_change=lambda: None,
                 on_account_change=lambda: None):
        self._log = log
        self._on_change = on_change        # called when the list or the recording state changes
        self.on_deaf_mic = None            # called once in a recording whose microphone gives nothing (meeting_assist.attach)
        self._mic_watch = None             # the thread that looks at the microphone while a meeting records
        self._deaf_said = None             # the recording it was said for
        self.on_no_voice = None            # called when a meeting finished here has only the others' words (the same)
        self.on_no_words = None            # called when a meeting finished here has no words (meeting_assist.attach)
        self._on_account_change = on_account_change   # sync started, ended, or the account signed this computer out
        self._sync = {"syncing": False, "last_synced_at": "", "error": ""}
        self._sync_scope = ""              # the account `last_synced_at` belongs to
        self._sync_lock = threading.Lock()
        self._auto_sync = False
        self._lock = threading.Lock()
        self._service = None
        self._watching = False
        self._writing: set[str] = set()   # meetings stopped here whose notes are still being written
        self._toggle_lock = threading.Lock()
        self._toggled_at = 0.0
        self._live_stop = None            # ends the loop that sends a recording's words (live_push.py)
        self._live_others = None          # recordings on the account's other devices (live_others.py)
        self._team_asked = -TEAM_EVERY_S  # when the service was last asked what the team is (monotonic)
        self._team_scope = ""             # ... and for which account

    # ── the engine ──────────────────────────────────────────────────────────
    def _svc(self):
        with self._lock:
            if self._service is None:
                # The engine's own key store is the system keychain under another
                # app's name: Waffler's keys (the environment) are the only source.
                os.environ.setdefault("NATTER_NO_KEYRING", "1")
                _share_waffler_keys()
                try:
                    from src.meetings.service import Service
                except ImportError:
                    from meetings.service import Service
                t = time.time()
                self._service = Service()
                self._service.account_sync = self._account_round
                # A microphone lost during a meeting: the page and the menu bar hear at once.
                self._service.on_change = self._on_change
                # Meetings Waffler could not finish (a part not written down,
                # notes not written) are tried again by themselves from now on.
                self._service.start_retry_loop()
                # Signed in, with a Claude connector: the words of a meeting being
                # recorded go to the account every half minute, for Claude (live_push.py).
                self._start_live(self._service)
                self._fetch_voice_model_if_wanted(self._service.store)
                self._log(f"[meetings] engine ready in {time.time() - t:.1f}s")
            return self._service

    def _start_live(self, svc) -> None:
        try:
            push = _engine("live_push")
            # A "stop" from another device of the account is this app's own Stop.
            pusher = push.LivePusher(svc.store, svc.state, self._live_send, log=self._log, stop=self.stop,
                                     on_no_team=self.forget_team, confirm_team=self.confirm_team)
            ts = _engine("team_space")
            others = _engine("live_others").LiveOthers(svc.state, self._live_send, device=push.device_name,
                                                       log=self._log, team=lambda: ts.current(svc.store))
        except Exception as e:  # noqa: BLE001
            self._log(f"[live] not started: {type(e).__name__}")
            return
        self._live_stop = threading.Event()
        MeetingsController._live_loops.add(self._live_stop)
        self._live_others = others
        threading.Thread(target=pusher.run, args=(self._live_stop,), daemon=True, name="meetings-live").start()
        threading.Thread(target=others.run, args=(self._live_stop,), daemon=True, name="meetings-live-others").start()

    def live_others(self) -> dict:
        """Recordings on the account's other devices, for the Meetings page's banner."""
        others = self._live_others
        return others.snapshot() if others is not None else {"signed_in": False, "meetings": [], "age_s": 0.0}

    def live_stop(self, meeting_id: str) -> dict:
        """Ask another device of the account to stop the recording it is making."""
        others = self._live_others
        if others is None:
            return {"ok": False, "error": "Sign in to your account first."}
        return others.stop(meeting_id)

    @staticmethod
    def _live_send(method: str, path: str, body):
        """One request to the account this computer is signed in to: (status,
        answer, Retry-After seconds), or None when signed out. Raises when the
        service could not be reached. The token is never logged."""
        acct = _account()
        cred = acct.sync_credentials()
        if not cred:
            return None
        client = acct.http_client(cred["server"], 20.0)
        try:
            r = client.request(method, path, json=body,
                               headers={"Authorization": f"Bearer {cred['token']}"})
        finally:
            client.close()
        try:
            answer = r.json()
        except Exception:  # noqa: BLE001
            answer = None
        try:
            wait = float(r.headers.get("Retry-After", ""))
        except ValueError:
            wait = None
        return r.status_code, answer, wait

    def _fetch_voice_model_if_wanted(self, store) -> None:
        """"Recognise people by voice" is on but the voice model is not here
        (the last fetch did not finish): fetch it now, in the background.
        Never while the setting is off (voice_download.py). Never raises."""
        try:
            if not _engine("people_memory").enabled(store):
                return
            fetch = _engine("voice_download")
            if not fetch.present():
                fetch.start()
                self._log("[meetings] fetching the voice model (Recognise people by voice is on)")
        except Exception as e:  # noqa: BLE001
            self._log(f"[meetings] voice model not fetched: {type(e).__name__}")

    def warm_up(self) -> None:
        """Start the meetings engine in the background, for Waffler's start:
        a meeting Waffler closed in the middle of is finished, and anything
        waiting to be tried again is tried, without the Meetings tab being
        opened. Returns at once; never raises."""
        def run():
            try:
                self._svc()
            except Exception as e:  # noqa: BLE001
                self._log(f"[meetings] engine not started: {type(e).__name__}")
        threading.Thread(target=run, daemon=True, name="meetings-warm-up").start()

    # ── the account: the meetings sync with it ──────────────────────────────
    def _set_sync(self, **changes) -> None:
        with self._sync_lock:
            self._sync.update(changes)
        try:
            self._on_account_change()
        except Exception:  # noqa: BLE001
            pass

    def sync_state(self) -> dict:
        """{"syncing", "last_synced_at", "error"} for the Account page."""
        with self._sync_lock:
            return dict(self._sync)

    def _account_round(self, store) -> None:
        """One sync with the account this computer is signed in to. The
        engine calls this (sync_soon, start_auto_sync, sync_now), one round at
        a time, never on a thread that records. Signed out, it does nothing.
        Never raises; the log gets a word about a failure, never a secret."""
        acct = _account()
        cred = acct.sync_credentials()
        if not cred:
            return
        if self._sync_scope != cred["scope"]:          # the first round, or another account
            last = store.settings().get(ACCOUNT_LAST_SYNCED) or {}
            self._sync_scope = cred["scope"]
            with self._sync_lock:
                self._sync["last_synced_at"] = last.get("at", "") if last.get("scope") == cred["scope"] else ""
        before = self.sync_state()["error"]
        self._set_sync(syncing=True)
        error, done = "", {}
        try:
            sync = _engine("sync")
            try:
                client = acct.http_client(cred["server"], acct.SYNC_TIMEOUT_S)
                try:
                    out = sync.sync_with_hub(store, client=client, token=cred["token"],
                                             cursors_key=ACCOUNT_CURSORS, scope=cred["scope"])
                finally:
                    client.close()
                team_out = self._team_round(store, acct, cred, sync)
                out = {k: out.get(k, 0) + team_out.get(k, 0) for k in ("pulled", "pushed", "skipped")}
                at = _engine("store").now_iso()
                store.set_settings({ACCOUNT_LAST_SYNCED: {"scope": cred["scope"], "at": at}})
                done = {"last_synced_at": at}
                skipped = out.get("skipped") or 0      # rows from the service that did not pass the checks
                if out["pulled"] or out["pushed"] or skipped or before:
                    self._log(f"[account] synced: {out['pulled']} in, {out['pushed']} out"
                              + (f", {skipped} skipped (not valid, never applied)" if skipped else ""))
                if out["pulled"]:
                    self._on_change()                  # meetings from another device are in the list
            except sync.SyncError as e:
                error = acct.sync_refusal(e.status, e.detail, e.code, cred["token"])
                if e.status == 401:                    # removed from the account: the token is forgotten
                    self._log("[account] sync refused (answer 401): this computer is no longer signed in")
                elif error != before:                  # said once, not every two minutes
                    answer = f"answer {e.status}" if e.status else (
                        "an answer too large to accept" if e.code == sync.PAGE_TOO_LARGE else "no answer")
                    self._log(f"[account] sync did not go through ({answer}); it will be tried again")
        except Exception as e:  # noqa: BLE001
            error = acct.FAILED
            if error != before:
                self._log(f"[account] sync failed: {type(e).__name__}")
        finally:
            self._set_sync(syncing=False, error=error, **done)

    # ── the team's space (src/meetings/team_space.py) ───────────────────────
    def _team_round(self, store, acct, cred, sync) -> dict:
        """The team's half of a round: what the team is (asked when due), then
        its sync. {"pulled", "pushed", "skipped"}; nothing in no team. A
        refusal that is not about the team raises, as the own round's do."""
        ts = _engine("team_space")
        saved = store.settings().get(ts.KEY)
        if isinstance(saved, dict) and saved.get("scope") not in (None, "", cred["scope"]):
            self._forget_team(store, "another account's team")
        # A recording that went to the team by the choice this computer knew of: the service is
        # asked first whether that still stands. No answer: the team's round waits for one.
        team = self._team_check(store, cred, force=bool(ts.unconfirmed(store)))
        if ts.unconfirmed(store):
            return {}
        for _ in range(2):
            if not team:
                return {}
            client = acct.http_client(cred["server"], acct.SYNC_TIMEOUT_S)
            try:
                return sync.sync_with_hub(store, client=client, token=cred["token"], cursors_key=ts.CURSORS,
                                          scope=f"{cred['scope']}#{team['id']}", space="team")
            except sync.SyncError as e:
                if e.status == 404 and e.code == "no_team":
                    self._forget_team(store, "no longer in the team")
                    return {}
                if e.code != sync.TEAM_CHANGED:
                    raise
                self._forget_team(store, "in another team now")
                team = self._team_check(store, cred, force=True)
            finally:
                client.close()
        return {}

    def _team_check(self, store, cred, force: bool = False) -> dict | None:
        """The team as this computer knows it, asked of the service first
        when it has not been for TEAM_EVERY_S (or for this account)."""
        ts = _engine("team_space")
        now = time.monotonic()
        if force or self._team_scope != cred["scope"] or now - self._team_asked >= TEAM_EVERY_S:
            self._team_asked, self._team_scope = now, cred["scope"]
            got = _account().team_get()
            if got.get("ok"):
                self._take_team(store, got.get("team"), cred["scope"])
            elif got.get("reason") in ("no_teams", "no_team"):
                self._take_team(store, None, cred["scope"])
        return ts.current(store)

    def _take_team(self, store, team, scope: str) -> None:
        """What the service said the team is: kept, and the team's copy here
        forgotten when the person is in no team now or in another one."""
        ts = _engine("team_space")
        old, new = ts.current(store), ts.from_service(team)
        if old and (new is None or new["id"] != old["id"]):
            self._forget_team(store, "no longer in the team" if new is None else "in another team now")
        if new is None and old is None:
            if store.settings().get(ts.KEY) is not None:
                ts.remember(store, None)
            return
        if new is not None:
            ts.remember(store, {**new, "scope": scope})
            back = ts.settle(store)
            if back:
                self._log(f"[team] {back} new recording(s) kept as your own: that was chosen on another device")
                self._on_change()
            if old is None or old != {k: new[k] for k in old}:
                self._on_change()

    def _forget_team(self, store, why: str) -> None:
        ts = _engine("team_space")
        had = ts.current(store) is not None
        done = ts.forget(store)
        if had or done["dropped"] or done["kept"]:
            self._log(f"[team] the team's copy here was forgotten ({why}): {done['dropped']} gone, "
                      f"{done['kept']} kept as your own")
            self._on_change()

    def confirm_team(self) -> None:
        """Ask the service now what the team is and where new recordings go
        (the live words of one that just began wait for it). Never raises."""
        try:
            cred = _account().sync_credentials()
            if cred:
                self._team_check(self._svc().store, cred, force=True)
        except Exception as e:  # noqa: BLE001
            self._log(f"[team] not asked: {type(e).__name__}")

    def forget_team(self) -> None:
        """Forget the team's copy on this computer (the person left it, was
        taken out of it, or deleted their account). Never raises."""
        try:
            if self._service is not None:
                self._forget_team(self._service.store, "no longer in the team")
        except Exception as e:  # noqa: BLE001
            self._log(f"[team] not forgotten: {type(e).__name__}")

    def team_changed(self, team) -> None:
        """Settings, Account changed the team (made, joined, renamed, left,
        "New recordings go to"): `team` is the service's answer's `team`.
        Kept at once; the caller has the meetings sync soon (sync_soon).
        Never raises."""
        try:
            svc = self._svc()
            cred = _account().sync_credentials()
            self._take_team(svc.store, team, cred["scope"] if cred else "")
            self._team_asked, self._team_scope = time.monotonic(), cred["scope"] if cred else ""
        except Exception as e:  # noqa: BLE001
            self._log(f"[team] not taken: {type(e).__name__}")

    def sync_soon(self) -> None:
        """A round soon, in the background, when signed in. Never raises."""
        try:
            if self._service is not None and _account().sync_credentials():
                self._service.sync_soon()
        except Exception:  # noqa: BLE001
            pass

    def team(self) -> dict | None:
        """The team as this computer knows it (team_space.current), or None."""
        try:
            return _engine("team_space").current(self._svc().store)
        except Exception:  # noqa: BLE001
            return None

    def move_meeting(self, note_id: str, into_team: bool) -> dict:
        """Move one of the person's meetings into the team, or take one they
        added back out. The service copies it under a new id and leaves a
        deletion where it was (docs/TEAMS.md); here what this computer has of
        it goes up first, its audio goes with it to the new id, and the new
        one is brought down. {"ok", "id"} or {"ok": False, "error"}."""
        svc = self._svc()
        store, ts = svc.store, _engine("team_space")
        team = ts.current(store)
        if not team:
            return {"ok": False, "error": NOT_IN_TEAM}
        note = store.get_note(note_id) if isinstance(note_id, str) else None
        if not note or note["deleted"]:
            return {"ok": False, "error": "That meeting no longer exists."}
        if (note.get("space") == "team") == bool(into_team):
            return {"ok": False, "error": "It is there already."}
        if not into_team and not (team["me_id"] and note.get("added_by_id") == team["me_id"]):
            return {"ok": False, "error": "Only the person who added a meeting can take it back."}
        st = svc.state() or {}
        if note.get("status") in ("recording", "processing") or (st.get("recording") and st.get("note_id") == note_id):
            return {"ok": False, "error": MOVE_BUSY}
        acct = _account()
        if not acct.sync_credentials():
            return {"ok": False, "error": acct.NOT_SIGNED_IN}
        if not svc.sync_now():                         # what this computer has of it, there first
            return {"ok": False, "error": SYNC_BUSY}
        if self.sync_state()["error"]:
            return {"ok": False, "error": self.sync_state()["error"]}
        moved = acct.team_move(note_id, bool(into_team))
        if not moved.get("ok"):
            if moved.get("reason") == "no_team":
                self._forget_team(store, "no longer in the team")
            return {"ok": False, "error": moved.get("error") or acct.FAILED}
        new = moved["id"]
        store.move_audio(note_id, new)
        store.drop_note(note_id)                       # it lives on as `new`; the service left a deletion
        self._log(f"[team] meeting moved {'into the team' if into_team else 'back to your own'}")
        svc.sync_now()                                 # brings the new one here
        self._on_change()
        return {"ok": True, "id": new}

    def start_sync(self, every_s: float = SYNC_EVERY_S) -> None:
        """Signed in: sync now and every couple of minutes from here on.
        Asked again (signed in a second time), it syncs now and leaves the
        one loop running."""
        svc = self._svc()
        with self._sync_lock:
            running, self._auto_sync = self._auto_sync, True
        if running:
            svc.sync_soon()
        else:
            svc.start_auto_sync(every_s)

    def sync_now(self) -> dict:
        """ "Sync now": a round, waited for. {"ok", "sync"}, with "error"
        (one sentence) when it did not go through."""
        if not self._svc().sync_now():
            return {"ok": False, "error": SYNC_BUSY, "reason": "busy", "sync": self.sync_state()}
        state = self.sync_state()
        if state["error"]:
            return {"ok": False, "error": state["error"], "reason": "sync", "sync": state}
        return {"ok": True, "sync": state}

    def account_signed_out(self) -> None:
        """Signed out: nothing is left to say about syncing."""
        self._sync_scope = ""
        self._set_sync(syncing=False, last_synced_at="", error="")

    # ── recording ───────────────────────────────────────────────────────────
    def state(self) -> dict:
        if self._service is None:
            return {"recording": False, "note_id": None, "elapsed_s": 0, "sources": [], "warnings": [],
                    "sources_down": []}
        s = self._service.state()
        return {"recording": bool(s.get("recording")), "note_id": s.get("note_id"),
                "elapsed_s": s.get("elapsed_s") or 0, "sources": s.get("sources") or [],
                "warnings": s.get("warnings") or [], "sources_down": s.get("sources_down") or []}

    def hearing(self) -> dict:
        """Is the meeting being recorded hearing each side? {"mic": {...},
        "system": {...}} (src/meetings/hearing.py), read from the recorder's
        own state, which this does not change; {} when nothing records. The
        Meetings page reads the same memory with its state. Never raises."""
        try:
            if self._service is None:
                return {}
            s = self._service.state() or {}
            if not s.get("recording"):
                return {}
            supported = True
            if "system" not in (s.get("sources") or []):
                supported = bool(_engine("recorder").SystemSource.supported())
            return _engine("hearing").read(s, self._service.store.settings(), supported)
        except Exception:  # noqa: BLE001
            return {}

    def bar_hearing(self) -> dict:
        """The meeting bar's two meters and their states (hearing.bar)."""
        try:
            return _engine("hearing").bar(self.hearing())
        except Exception:  # noqa: BLE001
            return {}

    def _listen_for_mic(self) -> None:
        """While a meeting records, look at its microphone once a second, on
        every computer (the meeting bar is on the Mac only). One at a time."""
        with self._lock:
            if self._mic_watch is not None and self._mic_watch.is_alive():
                return

            def run():
                while True:
                    try:
                        heard = self.hearing()
                        if not heard:
                            return                      # finished
                        self._say_deaf_mic(heard)
                    except Exception as e:  # noqa: BLE001 - never at the recording's cost
                        self._log(f"[meetings] microphone watch: {type(e).__name__}")
                        return
                    time.sleep(MIC_LOOK_S)
            self._mic_watch = threading.Thread(target=run, daemon=True, name="meetings-mic-watch")
            self._mic_watch.start()

    def _say_deaf_mic(self, heard: dict) -> None:
        """A microphone that could not be opened, or has given no sound at all
        since the recording began (hearing.DEAD_MIC_S), is said out loud, once
        a recording: a colour on the bar and a line on the Meetings page were
        missed for a whole meeting (17 Dec 2026). One that worked and then
        went quiet is left to the bar: that is mostly someone muted."""
        mic = (heard or {}).get("mic") or {}
        if not (mic.get("state") == "missing" or (mic.get("state") == "quiet" and mic.get("never"))):
            return
        s = self._service.state() or {}
        key = (s.get("note_id"), s.get("session_n"))
        if key == self._deaf_said:
            return
        self._deaf_said = key
        self._log(f"[meetings] the microphone gives no sound: {mic.get('state')} ({key[0]})")
        if self.on_deaf_mic:
            self.on_deaf_mic()

    def _engine_or_reason(self):
        """(the engine, "") or (None, a plain sentence saying why it could
        not start). Never raises: the hotkey's handler does not catch, and a
        failure there was said nowhere."""
        try:
            return self._svc(), ""
        except Exception as e:  # noqa: BLE001
            self._log(f"[meetings] engine not started: {type(e).__name__}: {e}")
            try:
                reason = _engine("recorder").db_trouble(e)
            except Exception:  # noqa: BLE001
                reason = f"something went wrong ({type(e).__name__})."
            return None, "Meetings can't start: " + reason

    @staticmethod
    def before_recording() -> None:
        """A meeting is about to record: a check before a meeting that is
        running stops first, its test sound over, so that sound is never in
        the meeting (src/preflight.py yield_to_meeting). Whichever copy of
        the module the app loaded; nothing is imported for it. Never raises.
        Called by start() and by the Meetings page's own record button."""
        for name in ("preflight", "src.preflight"):
            mod = sys.modules.get(name)
            if mod is not None:
                try:
                    mod.yield_to_meeting()
                except Exception:  # noqa: BLE001
                    pass

    def after_recording_start(self) -> None:
        """The meeting's start is over, started or not: from now on whether
        it records says whether a check may start (src/preflight.py
        meeting_start_over), so a start that failed never holds a check
        back. Its microphone is looked at from here on. Never raises."""
        try:
            self._listen_for_mic()
        except Exception:  # noqa: BLE001 - a recording never fails for this
            pass
        for name in ("preflight", "src.preflight"):
            mod = sys.modules.get(name)
            if mod is not None:
                try:
                    mod.meeting_start_over()
                except Exception:  # noqa: BLE001
                    pass

    def start(self, ai_app: str | None = None) -> dict:
        """Start a meeting. With ``ai_app`` ("Claude"), a voice chat with that
        AI (src/meetings/ai_chat.py): its own notes template, and the
        computer's sound named after the AI."""
        svc, why = self._engine_or_reason()
        if svc is None:
            return {"ok": False, "error": why, **self.state()}
        if svc.state().get("recording"):
            return {"ok": True, **self.state()}
        self.before_recording()
        try:
            # The template for new meetings, as the Meetings page uses ("General"
            # unless the person picked another).
            try:
                from src.meetings import note_templates
            except ImportError:
                from meetings import note_templates
            # In a team, "New recordings go to" may say the team's space.
            space, by, by_id = _engine("team_space").recording_space(svc.store)
            into = {"space": space, "added_by": by, "added_by_id": by_id} if space else {}
            if ai_app:
                try:
                    from src.meetings import ai_chat
                except ImportError:
                    from meetings import ai_chat
                note = svc.start_recording(template_id=ai_chat.TEMPLATE_ID, **into)
                try:
                    ai_chat.begin(svc.store, note["id"], ai_app)
                except Exception as e:  # noqa: BLE001 - the recording goes on as a plain meeting
                    self._log(f"[meetings] AI chat not named: {type(e).__name__}")
            else:
                note = svc.start_recording(template_id=note_templates.default_id(svc.store), **into)
        except Exception as e:  # noqa: BLE001 — a plain sentence for the person, the type for the log
            self._log(f"[meetings] start failed: {type(e).__name__}: {e}")
            return {"ok": False, "error": str(e) or "The recording couldn't start.", **self.state()}
        finally:
            self.after_recording_start()
        self._log(f"[meetings] recording started ({note['id']})")
        self._on_change()
        return {"ok": True, **self.state()}

    def stop(self) -> dict:
        svc, why = self._engine_or_reason()
        if svc is None:
            return {"ok": False, "error": why, "note_id": None, **self.state()}
        if not svc.state().get("recording"):
            return {"ok": True, "note_id": None, **self.state()}
        try:
            note = svc.stop_recording()
        except Exception as e:  # noqa: BLE001 - the recorder is stopped all the same (Recorder.stop)
            self._log(f"[meetings] stop: {type(e).__name__}: {e}")
            note = None
        note_id = note["id"] if note else None
        self._log(f"[meetings] recording finished ({note_id})")
        self._on_change()
        if note_id:
            self._writing.add(note_id)
            self._watch(note_id)
        return {"ok": True, **self.state(), "note_id": note_id}

    def on_input_devices(self, devices) -> None:
        """The computer's microphones, from the device monitor's poll
        (src/audio_device_monitor.py on_devices, every 2 s): when the list
        changes, a meeting's lost microphone is tried again at once
        (Recorder.devices_changed). Never raises."""
        try:
            names = sorted(str(d.get("name") if isinstance(d, dict) else getattr(d, "name", "")) for d in devices or [])
            if names == getattr(self, "_input_names", None):
                return
            self._input_names = names
            if self._service is not None:
                self._service.recorder.devices_changed()       # nothing down: nothing happens
        except Exception:  # noqa: BLE001
            pass

    def toggle(self) -> dict:
        """Start a meeting, or finish the one running. `started` says which.

        One at a time, and not twice in quick succession: a burst of double
        taps (or a tap and a click) is one decision, not three. A toggle that
        arrives within TOGGLE_GAP_S of the last is ignored (`ignored`: True)."""
        if not self._toggle_lock.acquire(blocking=False):
            return {"ok": True, "ignored": True, **self.state()}
        try:
            if time.time() - self._toggled_at < TOGGLE_GAP_S:
                return {"ok": True, "ignored": True, **self.state()}
            if self.state()["recording"]:
                result = {**self.stop(), "started": False}
            else:
                result = {**self.start(), "started": True}
            self._toggled_at = time.time()
            return result
        finally:
            self._toggle_lock.release()

    def _only_the_others(self, note_id: str) -> bool:
        """Did the last recording of this meeting hear a real conversation
        through the computer, and not one word through the microphone? A
        microphone that gives only a faint hiss looks alive to every other
        check (hearing.py), and the meeting has words, so nothing was said."""
        db = self._service.store.db
        n = db.execute("SELECT max(n) FROM sessions WHERE note_id=?", (note_id,)).fetchone()[0]
        got = {r[0]: (r[1], r[2] or 0.0) for r in db.execute(
            "SELECT source,count(*),sum(end_s-start_s) FROM segments WHERE note_id=? AND session_n=? GROUP BY source",
            (note_id, n))}
        return "mic" not in got and got.get("system", (0, 0.0))[1] >= ONLY_OTHERS_S

    def _say_no_words(self, note: dict | None) -> None:
        """A meeting that ended with no words is said at once, wherever the
        person is, never left to be found empty later. Never raises."""
        try:
            service = _engine("service")
            if note and self.on_no_words and note.get("error") in (service.NO_SPEECH, service.NO_WORDS):
                self._log(f"[meetings] no words in the recording ({note['id']})")
                self.on_no_words(note)
            elif note and self.on_no_voice and not note.get("error") and self._only_the_others(note["id"]):
                self._log(f"[meetings] nothing from the microphone was written down ({note['id']})")
                self.on_no_voice(note)
        except Exception as e:  # noqa: BLE001
            self._log(f"[meetings] no-words message: {type(e).__name__}")

    def _watch(self, note_id: str) -> None:
        """Tell the page when the notes are written (or could not be)."""
        def run():
            try:
                watch()
            finally:
                self._writing.discard(note_id)

        def watch():
            deadline = time.time() + 900
            said = ""
            while time.time() < deadline:
                time.sleep(WATCH_EVERY_S)
                try:
                    note = self._service.store.get_note(note_id)
                    part = self._service.recorder.progress.get(note_id, "")
                except Exception:  # noqa: BLE001
                    return
                if not note or note.get("status") != "processing":
                    break
                if part != said:
                    # A long meeting written down in parts ("Part 2 of 5"):
                    # Home says which, and the wait is as long as the parts take.
                    said, deadline = part, time.time() + 900
                    self._on_change()
            self._on_change()
            self._say_no_words(note)
        threading.Thread(target=run, daemon=True, name="meetings-watch").start()

    # ── notes ───────────────────────────────────────────────────────────────
    def list(self, query: str = "") -> list[dict]:
        svc = self._svc()
        notes = svc.store.list_notes(query=query or "")
        parts = svc.recorder.progress              # a meeting being written down in parts: "Part 2 of 5"
        for note in notes:
            if note["id"] in parts:
                note["progress"] = parts[note["id"]]
        return notes

    def get(self, note_id: str) -> dict | None:
        svc = self._svc()
        note = svc.store.get_note(note_id, with_segments=True)
        if not note or note.get("deleted"):
            return None
        note["has_audio"] = svc.has_audio(note_id)
        return note

    def rename(self, note_id: str, title: str) -> dict | None:
        self._svc().store.update_note(note_id, title=title.strip(), title_locked=1 if title.strip() else 0)
        self._on_change()
        return self.get(note_id)

    def delete(self, note_id: str) -> None:
        svc = self._svc()
        note = svc.store.get_note(note_id)
        if not note:                               # only a meeting that exists (an id is never a path)
            return
        ts = _engine("team_space")
        if not note.get("deleted") and not ts.may_delete(note, ts.current(svc.store)):
            raise NotTheirs(NOT_THEIRS)
        if svc.state().get("note_id") == note_id:
            svc.stop_recording()
        svc.delete_note(note_id)
        self._on_change()

    def ask(self, question: str, note_id: str | None = None, history: list | None = None,
            extra: str = "", on_text=None) -> dict:
        return self._svc().ask(question, note_id, history or [], extra=extra, on_text=on_text)

    # ── quitting, updating, restarting ──────────────────────────────────────
    def busy(self) -> str:
        """What ending Waffler now would cut off: MEETING_RECORDING,
        MEETING_WRITING (what was recorded is still being saved or written
        down, or its notes are still being written), or "" when nothing.
        An update or a restart waits while this says anything."""
        svc = self._service
        if svc is None:
            return ""
        try:
            if svc.state().get("recording"):
                return MEETING_RECORDING
            if svc.recorder.busy_any():
                return MEETING_WRITING
            if self._writing:
                return MEETING_WRITING
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def shutdown(self, timeout: float = SHUTDOWN_SAVE_S) -> None:
        """A recording still running is stopped, which puts the last of its
        audio on disk, and Waffler waits no more than `timeout` seconds for
        that. It does not wait for the transcriber: what was recorded is
        written down, and its notes written, the next time Waffler starts
        (the engine finishes a meeting it was closed in the middle of). Every
        way Waffler ends comes here first (src/safe_exit.py)."""
        svc = self._service
        if svc is None:
            return
        try:
            if not svc.state().get("recording"):
                return
        except Exception as e:  # noqa: BLE001
            self._log(f"[meetings] shutdown: {type(e).__name__}")
            return
        self._log("[meetings] stopping a running recording before quit")
        done = threading.Event()

        def stop():
            try:
                svc.stop_recording()
            except Exception as e:  # noqa: BLE001
                self._log(f"[meetings] shutdown: {type(e).__name__}")
            finally:
                done.set()
        threading.Thread(target=stop, daemon=True, name="meetings-stop-at-quit").start()
        if not done.wait(float(timeout)):
            self._log("[meetings] quit: the last of the meeting was still being saved")

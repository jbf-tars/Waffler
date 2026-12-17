"""Recording a voice chat with an AI (src/call_watch.py, src/meeting_assist.py,
src/meetings/ai_chat.py, src/mic_users.py, src/win_audio_sessions.py): fake
microphone users and fake programs playing sound, a real meetings store. No
device, no window."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import notifier  # noqa: E402
import pill  # noqa: E402
from src import call_watch as cw  # noqa: E402
from src import meeting_assist as ma  # noqa: E402
from src import mic_users as mu  # noqa: E402
from src import win_audio_sessions as was  # noqa: E402
from src.call_watch import MicUser  # noqa: E402
from src.meetings import ai_chat, speakers  # noqa: E402
from src.meetings.store import BUILTIN_TEMPLATES, Store  # noqa: E402

CLAUDE_MAC = MicUser(500, "com.anthropic.claudefordesktop.helper", "Claude Helper (Renderer)")
CHATGPT_WIN = MicUser(600, "", "ChatGPT")
HUME = MicUser(700, "", "hume-voice", "Hume")              # an app no list knows
SPOTIFY = MicUser(800, "com.spotify.client", "Spotify")
WISPR = MicUser(900, "com.electron.wispr-flow", "Wispr Flow")
OBS = MicUser(950, "", "obs64")
WAFFLER = MicUser(1, "", "Waffler")


# ── which app is a voice chat ───────────────────────────────────────────────

@pytest.mark.parametrize("user,label", [
    (CLAUDE_MAC, "Claude"),
    (CHATGPT_WIN, "ChatGPT"),
    (MicUser(1, "com.openai.chat", "ChatGPT"), "ChatGPT"),
    (MicUser(1, "com.todesktop.230313mzl4w4u92", "Cursor"), "Cursor"),
    (MicUser(1, "", "M365Copilot", "Microsoft 365 Copilot"), "Copilot"),
    (MicUser(1, "", "msedgewebview2", "Microsoft Copilot"), "Copilot"),
    (MicUser(1, "ai.perplexity.mac", "Perplexity"), "Perplexity"),
    (MicUser(1, "", "Grok"), "Grok"),
    (MicUser(1, "", "Gemini"), "Gemini"),
])
def test_known_ai_apps_by_name(user, label):
    assert cw.classify(user) == (cw.AI, label)


@pytest.mark.parametrize("user,kind", [(WISPR, cw.DICTATION), (OBS, cw.SYSTEM), (WAFFLER, cw.OWN),
                                       (MicUser(1, "", "audiodg"), cw.SYSTEM), (HUME, cw.OTHER),
                                       (MicUser(1, "com.obsproject.obs-studio", "OBS"), cw.SYSTEM)])
def test_what_is_never_a_chat(user, kind):
    assert cw.classify(user)[0] == kind


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def run(holders, playing, seconds=4, watch=None):
    clock = Clock()
    watch = watch or cw.CallWatch(clock=clock, own_pids={1})
    watch._clock = clock
    events = []
    for _ in range(seconds):
        clock.t += 1
        events += watch.tick(holders, recording=False, playing=playing)
    return events


def test_an_ai_app_talking_brings_the_offer():
    assert run([CLAUDE_MAC], playing=None) == [cw.Event(cw.OFFER_RECORD, app="Claude", chat=True)]


def test_any_app_holding_the_microphone_while_it_plays_is_a_chat():
    assert run([HUME], playing=[MicUser(700, "", "hume-voice")]) == \
        [cw.Event(cw.OFFER_RECORD, app="Hume", chat=True)]
    # Its sound is heard by app, not only by process (a helper plays it).
    assert run([MicUser(10, "com.example.voicebot", "VoiceBot")],
               playing=[MicUser(11, "com.example.voicebot.helper", "VoiceBot Helper")]) == \
        [cw.Event(cw.OFFER_RECORD, app="VoiceBot", chat=True)]


def test_an_app_that_only_listens_is_left_alone():
    assert run([HUME], playing=[]) == []
    assert run([HUME], playing=None) == []


def test_music_playing_alone_is_not_a_chat():
    assert run([], playing=[SPOTIFY]) == []
    assert run([CHATGPT_WIN.__class__(5, "", "zoomit")], playing=[SPOTIFY]) == []   # a different app plays


def test_a_dictation_tool_waffler_and_recorders_never_are():
    for user in (WISPR, WAFFLER, OBS):
        assert run([user], playing=[user]) == []


def test_heard_once_counts_for_the_whole_hold_and_ends_with_it():
    clock = Clock()
    watch = cw.CallWatch(clock=clock, own_pids={1})
    clock.t += 1
    assert watch.tick([HUME], recording=False, playing=[HUME]) == []      # heard, not yet 2 s
    clock.t += 1
    assert watch.tick([HUME], recording=False, playing=[]) == []
    clock.t += 1
    assert watch.tick([HUME], recording=False, playing=[]) == [cw.Event(cw.OFFER_RECORD, app="Hume", chat=True)]
    clock.t += 1
    watch.tick([], recording=False, playing=[])                           # it let go
    assert watch._heard_playing == set()


def test_the_name_said_for_an_app_no_list_knows():
    assert cw.display_name(MicUser(1, "", "voice-pal")) == "Voice pal"
    assert cw.display_name(MicUser(1, "com.acme.talkie", "")) == "Talkie"
    assert cw.display_name(MicUser(1, "", "x", "A Very Long Product Name")) == "your AI"


def test_a_browser_keeps_its_ten_seconds_and_is_a_call():
    chrome = MicUser(300, "com.google.Chrome.helper", "Google Chrome Helper")
    assert run([chrome], playing=[chrome], seconds=8) == []
    assert run([chrome], playing=[chrome], seconds=12) == [cw.Event(cw.OFFER_RECORD, app="")]


# ── the offer, Record, and the meeting it makes ─────────────────────────────

class FakeController:
    def __init__(self, store):
        self.store = store
        self.recording, self.note_id, self.starts = False, None, []

    def state(self):
        return {"recording": self.recording, "note_id": self.note_id}

    def start(self, ai_app=None):
        self.starts.append(ai_app)
        note = self.store.create_note(template_id=ai_chat.TEMPLATE_ID if ai_app else "general")
        if ai_app:
            ai_chat.begin(self.store, note["id"], ai_app)
        self.recording, self.note_id = True, note["id"]
        return {"ok": True, "note_id": note["id"]}

    def stop(self):
        self.recording = False
        return {"ok": True}


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "m.db")
    ctl = FakeController(store)
    clock = Clock()
    shown, mic, out, read = [], [], [], []

    def players():
        read.append(1)
        return list(out)
    assist = ma.MeetingAssist(ctl, lambda: {}, lambda *a: shown.append(a), lambda: None,
                              holders=lambda: list(mic), players=players, own_pids={1},
                              clock=clock, run_later=lambda fn: fn())

    def ticks(n):
        for _ in range(n):
            clock.t += 1
            assist.tick()
    return type("Env", (), dict(store=store, ctl=ctl, shown=shown, mic=mic, out=out, read=read,
                                assist=assist, ticks=staticmethod(ticks)))


def test_chatgpt_voice_on_a_pc_offers_and_record_starts_an_ai_chat(env):
    env.mic.append(CHATGPT_WIN)
    env.ticks(4)
    kind, heading, body, buttons, seconds = env.shown[0]
    assert (kind, heading) == (ma.CHAT_OFFER_KIND, "Record this chat with ChatGPT?")
    p = pill.pill_for("info", heading, body, buttons, seconds)
    assert (p.kind, p.text, p.button["label"]) == (pill.ASK, "Record this chat with ChatGPT?", "Record")
    assert ma.MeetingAssist.owns(p.button["action"])
    env.assist.on_action(p.button["action"])
    assert env.ctl.starts == ["ChatGPT"]
    note = env.store.get_note(env.ctl.note_id)
    assert note["template_id"] == "ai-chat" and note["title"] == "Chat with ChatGPT"
    assert ai_chat.app_of(env.store, env.ctl.note_id) == "ChatGPT"
    assert env.read == []           # a known AI app: no need to look at what plays


def test_an_unknown_app_is_offered_only_once_its_sound_is_heard(env):
    env.mic.append(HUME)
    env.ticks(5)
    assert env.shown == [] and env.read
    env.out.append(MicUser(700, "", "hume-voice"))
    env.ticks(3)
    assert [s[1] for s in env.shown] == ["Record this chat with Hume?"]


def test_record_only_for_the_ai_the_offer_named(env):
    env.mic.append(CLAUDE_MAC)
    env.ticks(4)
    env.assist.on_action(ma.RECORD_CHAT_PREFIX + "Something else")
    assert env.ctl.starts == []
    env.assist.on_action(ma.RECORD_CHAT_PREFIX + "Claude")
    assert env.ctl.starts == ["Claude"]


def test_the_chat_ending_offers_to_finish_it(env):
    env.mic.append(CLAUDE_MAC)
    env.ticks(4)
    env.assist.on_action(ma.RECORD_CHAT_PREFIX + "Claude")
    env.ticks(3)
    env.mic.clear()
    env.ticks(6)
    finish = [s for s in env.shown if s[0] == ma.FINISH_KIND]
    assert finish and finish[0][1] == "Chat ended. Finish?"
    assert pill.pill_for("info", finish[0][1], finish[0][2], finish[0][3], 60).button["label"] == "Finish"
    # No "Tell them you're recording?" in a chat with an AI.
    assert ma.NOTICE_OFFER_KIND not in [s[0] for s in env.shown]


def test_the_offers_are_registered():
    assert notifier.KINDS[ma.CHAT_OFFER_KIND].severity == notifier.INFO
    for app in ("Claude", "ChatGPT", "Microsoft Copilot", "your AI"):
        h, b, btns = ma.record_chat_offer(app)
        p = pill.pill_for("info", h, b, btns, 20)
        assert p.kind == pill.ASK and p.text == h and len(p.text.split()) <= pill.MAX_WORDS


# ── labelling: "Me" and the AI by name ──────────────────────────────────────

def test_the_computer_s_sound_is_the_ai_by_name_and_never_split(tmp_path):
    store = Store(tmp_path / "m.db")
    note = store.create_note(template_id=ai_chat.TEMPLATE_ID)
    ai_chat.begin(store, note["id"], "Claude")
    per_source = {"mic": [{"start_s": 0.0, "end_s": 3.0, "text": "What should I call the new feature?"}],
                  "system": [{"start_s": 3.5, "end_s": 6.0, "text": "How about Loose Ends?"},
                             {"start_s": 7.0, "end_s": 7.4, "text": "Or Threads."}]}
    speakers.label_chunk(store, note["id"], per_source, {}, settings={})
    for source, segs in per_source.items():
        store.add_segments(note["id"], [dict(s, source=source) for s in segs])
    speakers.settle(store, note["id"])
    who = [(s["source"], s["who"]) for s in store.segments(note["id"])]
    assert who == [("mic", "Me"), ("system", "Claude"), ("system", "Claude")]
    text = store.transcript_text(note["id"])
    assert "Claude" in text and "Them" not in text and "Speaker 1" not in text


def test_a_meeting_is_not_a_chat(tmp_path):
    store = Store(tmp_path / "m.db")
    note = store.create_note()
    assert ai_chat.speaker_of(store, note["id"]) == "" and ai_chat.app_of(store, note["id"]) == ""
    with pytest.raises(KeyError):
        ai_chat.begin(store, "no-such-note", "Claude")


def test_begin_twice_is_one_speaker_and_keeps_a_title_given(tmp_path):
    store = Store(tmp_path / "m.db")
    note = store.create_note(title="Naming session", template_id=ai_chat.TEMPLATE_ID)
    a = ai_chat.begin(store, note["id"], "Claude")
    assert ai_chat.begin(store, note["id"], "Claude") == a
    assert store.get_note(note["id"])["title"] == "Naming session"


# ── the notes style ─────────────────────────────────────────────────────────

def test_the_ai_chat_notes_style():
    prompt = dict((t[0], t[2]) for t in BUILTIN_TEMPLATES)[ai_chat.TEMPLATE_ID]
    for part in ("Context for your AI", "Ideas", "Decisions", "Things to do", "Open questions"):
        assert f"'{part}'" in prompt
    assert prompt.index("Context for your AI") < prompt.index("'Ideas'")
    assert "always write 'Context for your AI'" in prompt
    assert "Claude suggested" not in prompt          # the AI's own name, whichever it is


def test_the_template_is_offered_with_the_others(tmp_path):
    store = Store(tmp_path / "m.db")
    t = store.template(ai_chat.TEMPLATE_ID)
    assert t["id"] == "ai-chat" and t["name"] == "AI chat" and t["builtin"] == 1


# ── what plays: Mac and Windows readers ─────────────────────────────────────

class FakeMacAudio:
    def __init__(self, procs):
        self.procs = procs            # obj -> (pid, bundle, input?, output?, name)

    def processes(self):
        return list(self.procs)

    def taking_input(self, obj):
        return self.procs[obj][2]

    def giving_output(self, obj):
        return self.procs[obj][3]

    def pid(self, obj):
        return self.procs[obj][0]

    def bundle_id(self, obj):
        return self.procs[obj][1]

    def name(self, pid):
        return next(p[4] for p in self.procs.values() if p[0] == pid)


def test_mac_players_are_the_processes_with_output_running():
    audio = FakeMacAudio({1: (500, "com.anthropic.claudefordesktop.helper", True, True, "Claude Helper"),
                          2: (800, "com.spotify.client", False, True, "Spotify"),
                          3: (900, "com.apple.Notes", False, False, "Notes")})
    assert [p.pid for p in mu.mac_players(audio)] == [500, 800]
    assert [p.pid for p in mu.mac_holders(audio)] == [500]


class FakeWinAudio(was.Reader):
    def __init__(self, render, procs):
        self.render, self.procs = render, procs

    def sessions(self, flow):
        return list(self.render) if flow == was.RENDER else []

    def processes(self):
        return dict(self.procs)


def test_windows_players_are_sessions_that_are_really_sounding():
    procs = {10: was.Proc("ChatGPT.exe", 4), 11: was.Proc("spotify.exe", 4), 12: was.Proc("chrome.exe", 4),
             13: was.Proc("msedgewebview2.exe", 14), 14: was.Proc("M365Copilot.exe", 4)}
    render = [was.Session(10, True, 0.3), was.Session(11, True, 0.001), was.Session(12, False, 0.5),
              was.Session(0, True, 0.4, system=True), was.Session(13, True, 0.2)]
    players = mu.windows_players(FakeWinAudio(render, procs))
    assert [(p.pid, p.name) for p in players] == [(10, "ChatGPT"), (14, "M365Copilot")]


# ── handed back to an AI: the Waffler connector names it ────────────────────

def test_the_connector_reads_the_chat_as_me_and_the_ai(tmp_path, monkeypatch):
    import json
    from src import claude_connector as cc
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("WAFFLER_DATA_DIR", str(data))
    monkeypatch.delenv("WAFFLER_MEETINGS_HOME", raising=False)
    store = Store()
    note = store.create_note(template_id=ai_chat.TEMPLATE_ID)
    ai_chat.begin(store, note["id"], "Claude")
    per_source = {"mic": [{"start_s": 0.0, "end_s": 2.0, "text": "Plan my week of training."}],
                  "system": [{"start_s": 2.5, "end_s": 6.0, "text": "Start with three easy runs."}]}
    speakers.label_chunk(store, note["id"], per_source, {}, settings={})
    for source, segs in per_source.items():
        store.add_segments(note["id"], [dict(s, source=source) for s in segs])
    store.update_note(note["id"], status="ready")
    page = json.loads(cc.call_tool("get_meeting_transcript", {"meeting_id": note["id"]})["content"][0]["text"])
    text = json.dumps(page)
    assert "Me: Plan my week of training." in text and "Claude: Start with three easy runs." in text
    assert "Them" not in text
    hits = json.loads(cc.call_tool("search_transcripts", {"keywords": ["easy runs"]})["content"][0]["text"])
    assert [h["speaker"] for h in hits["passages"]] == ["Claude"]

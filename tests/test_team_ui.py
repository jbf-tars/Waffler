"""Team spaces in the window: Settings, Account's Team part (ui/team.js, its
decisions in ui/logic.js), the live banner's teammate row (ui/meetings.js),
and the Meetings page build (ui/meetings-app) asking for spaces and moves.
The decisions run in Node; the rest is read from the source."""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from test_ui_logic import code_only, js, needs_node, read  # noqa: E402

TEAM = ("{ok: true, invites: [], team: {id: 'c'.repeat(32), name: 'Plane Sailing', role: 'owner', max_members: 10,"
        " you: {user_id: 'u1', name: 'James', new_recordings: 'team'},"
        " members: [{user_id: 'u1', name: 'James', email: 'james@example.com', role: 'owner', you: true},"
        "           {user_id: 'u2', name: 'Akash', email: 'akash@example.com', role: 'member', you: false}],"
        " invited: [{email: 'sam@example.com'}]}}")


@needs_node
def test_with_no_teams_on_the_service_nothing_is_shown():
    for reason in ("no_teams", "unavailable", "signed_out"):
        assert js(f"L.teamView({{ok: false, reason: '{reason}'}})") == {"state": "hidden"}
    assert js("L.teamView(null)") == {"state": "loading"}
    assert js("L.teamView({ok: false, reason: 'offline', error: 'No internet.'})") == {"state": "error", "text": "No internet."}


@needs_node
def test_no_team_shows_the_invitations_waiting():
    v = js("L.teamView({ok: true, team: null, invites: [{team_id: 'c'.repeat(32), team_name: 'Plane Sailing', invited_by: 'James'}]})")
    assert v["state"] == "none" and v["invites"][0]["team_name"] == "Plane Sailing"


@needs_node
def test_a_team_says_who_is_in_it_and_what_its_owner_may_do():
    v = js(f"L.teamView({TEAM})")
    assert v["state"] == "team" and v["name"] == "Plane Sailing" and v["owner"] is True
    assert v["line"] == "2 people, 1 invitation waiting." and v["canInvite"] and not v["full"]
    assert v["newRecordings"] == "team" and v["alone"] is False
    member = js(f"L.teamView(Object.assign({TEAM}, {{}})) && L.teamMemberLine({{role: 'owner', email: 'james@example.com'}})")
    assert member == "Owner · james@example.com"
    assert js("L.teamRecordingChoices('Plane Sailing')") == [{"value": "me", "label": "Me"},
                                                             {"value": "team", "label": "Plane Sailing"}]
    full = js("L.teamView({ok: true, invites: [], team: {id: 'c'.repeat(32), name: 'T', role: 'owner', max_members: 2,"
              " members: [{user_id: 'a', name: 'A'}, {user_id: 'b', name: 'B'}], invited: []}})")
    assert full["full"] is True and full["canInvite"] is False


@needs_node
def test_an_invitation_says_whether_the_person_was_emailed():
    assert js("L.teamInvited({ok: true, emailed: true})") == "Invited. We’ve emailed them how to join."
    for answer in ("{ok: true, emailed: false}", "{ok: true}", "null"):
        assert js(f"L.teamInvited({answer})").endswith("Tell them to open Waffler signed in with that address.")


@needs_node
def test_what_is_asked_before_something_is_undone():
    leave = js("L.teamConfirm('leave', '', 'Plane Sailing')")
    assert leave["title"] == "Leave Plane Sailing?" and "Meetings you added stay with the team, and ones recorded on this computer stay here too." in leave["desc"]
    remove = js("L.teamConfirm('remove', 'Akash', 'Plane Sailing')")
    assert remove["title"] == "Remove Akash from Plane Sailing?" and remove["yes"] == "Remove"
    assert "for good" in js("L.teamConfirm('delete', '', 'Plane Sailing')")["desc"]


def test_the_team_part_is_in_the_account_page_and_hidden_until_drawn():
    html = read("index.html")
    sec = html[html.index('id="acctIn"'):html.index('<h2 class="sh2">Devices</h2>')]
    assert '<div id="acctTeamPart" hidden>' in sec and 'id="acctTeam"' in sec and 'id="acctTeamError"' in sec
    assert html.index('<script src="account.js"></script>') < html.index('<script src="team.js"></script>')
    page = code_only(read("account.js"))
    assert "window.loadTeam(true)" in page and "window.loadTeam(false)" in page


def test_the_page_asks_python_one_way_and_python_has_it():
    page = code_only(read("team.js"))
    assert set(re.findall(r"\ba\.(account_\w+)", page)) == {"account_team"}
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    assert re.search(r"\n    def account_team\(self, action: str = \"get\", args=None\) -> dict:", app)
    actions = set(re.findall(r"call\('(\w+)'", page))
    assert actions <= set(re.findall(r'"(\w+)": "team_\w+"', app)), actions
    assert "innerHTML" not in page, "names and addresses from the service are set as text"


def test_never_the_old_name():
    for name in ("team.js",):
        assert "Natter" not in read(name)
    assert "Natter" not in (ROOT / "src" / "meetings" / "team_space.py").read_text(encoding="utf-8").split('"""', 2)[2]


def test_a_teammates_recording_in_the_banner_has_their_name_and_no_stop():
    page = code_only(read("meetings.js"))
    assert "'Recording now: ' + esc(m.by)" in page
    assert "const act = m.by ? ''" in page
    assert "if (!m || !a || m.by) return;" in page


def test_the_meetings_page_build_knows_spaces_and_moves():
    app = (ROOT / "ui" / "meetings-app" / "index.html").read_text(encoding="utf-8")
    script = re.search(r'src="\./assets/(index-[\w-]+\.js)"', app).group(1)
    bundle = (ROOT / "ui" / "meetings-app" / "assets" / script).read_text(encoding="utf-8")
    for words in ("/move-to-team", "/take-back", "&space=", "Added by you", "Added by ", "Whose meetings", "Take back"):
        assert words in bundle, words

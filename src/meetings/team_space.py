"""Team spaces on this computer: what it knows of the person's team.

A team (the account service's docs/TEAMS.md) is one shared space a few people
read and add to. This computer keeps the team's meetings beside the person's
own in the one meetings database, marked `space` "team" (store.py), and syncs
them with the team's space as a second round with cursors of its own
(sync.py, driven by src/meetings_ctl.py).

What it knows of the team itself is one setting in that database, KEY:
{"id", "name", "role", "me_id", "me_name", "new_recordings"}, written from the
service's `GET /api/team` (src/account.py team_get) and read by the recorder's
start (which space a new recording goes to), the live words sent to the
account, the Meetings page and the Claude connector on this computer (which
labels each meeting with its space). No team: no setting, and everything is
exactly as it was before teams.

When the person is no longer in the team (the service answers 404 `no_team`,
or `GET /api/team` says no team, or names another one), the team's copy here
is forgotten (`forget`): the team's meetings are not the person's to keep. A
meeting of theirs that the team has not had yet (being recorded, still being
written down, or changed since the team's last sync) stays, as their own, and
so does any meeting whose recording is on this computer: recordings are never
synced, so it is the only copy (store.py forget_space).
"""
from __future__ import annotations

import re

from .store import TEAM

KEY = "team_space"                         # the engine's settings: the team, or nothing
UNCONFIRMED = "team_unconfirmed"           # recordings given to the team by a choice not yet checked (ids)
CURSORS = "account_team_sync_cursors"      # how far the team's sync has got (sync.py)
_ID = re.compile(r"^[0-9a-f]{32}$")
NAME_MAX = 80


def _text(value, longest: int = NAME_MAX) -> str:
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    return text[:longest] if text.isprintable() else ""


def from_service(team) -> dict | None:
    """The team as GET /api/team's `team` says it, as it is kept here: None
    for no team, or for an answer that is not one (an id that is not an id)."""
    if not isinstance(team, dict) or not isinstance(team.get("id"), str) or not _ID.match(team["id"]):
        return None
    you = team.get("you") if isinstance(team.get("you"), dict) else {}
    wants = you.get("new_recordings")
    return {"id": team["id"], "name": _text(team.get("name")) or "Your team",
            "role": "owner" if team.get("role") == "owner" else "member",
            "me_id": you["user_id"] if isinstance(you.get("user_id"), str) and len(you["user_id"]) <= 64 else "",
            "me_name": _text(you.get("name")),
            "new_recordings": "team" if wants == "team" else "me"}


def current(store) -> dict | None:
    """The team this computer knows of, or None."""
    try:
        saved = store.settings().get(KEY)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(saved, dict) or not isinstance(saved.get("id"), str) or not _ID.match(saved["id"]):
        return None
    return {k: str(saved.get(k) or "") for k in ("id", "name", "role", "me_id", "me_name", "new_recordings")}


def remember(store, team: dict | None) -> None:
    """Keep what the service said of the team (from_service's shape), or
    that there is none."""
    store.set_settings({KEY: dict(team) if team else None})


def recording_space(store) -> tuple[str, str, str]:
    """Where a new recording goes: ("team", the person's name, their id)
    when they chose "New recordings go to: <team>", else ("", "", "")."""
    team = current(store)
    if team and team["new_recordings"] == "team":
        return TEAM, team["me_name"], team["me_id"]
    return "", "", ""


def unconfirmed(store) -> list[str]:
    """Recordings that went to the team because new ones do, as far as this
    computer knew. The choice is kept by the service for all the person's
    devices and may have changed on another one, so nothing of these is sent
    to the team until the service has been asked (settle)."""
    got = store.settings().get(UNCONFIRMED)
    return [i for i in got if isinstance(i, str)] if isinstance(got, list) else []


def recorded(store, note_id: str) -> None:
    """A recording into the team has begun."""
    store.set_settings({UNCONFIRMED: [i for i in unconfirmed(store) if i != note_id][-199:] + [note_id]})


def settle(store) -> int:
    """The service has just said what the team is (remember): if new
    recordings go to the person now, the unconfirmed ones are theirs. How
    many were."""
    ids = unconfirmed(store)
    if not ids:
        return 0
    team = current(store)
    moved = 0 if team and team["new_recordings"] == "team" else sum(store.make_own(i) for i in ids)
    store.set_settings({UNCONFIRMED: None})
    return moved


def keep_when_forgetting(store) -> list[str]:
    """The team's meetings this computer should keep as the person's own if
    the team's copy is forgotten now: ones being recorded or written down
    here, and ones the person added that the team has not had since they
    last changed (or never had)."""
    team = current(store) or {}
    pushed = (store.settings().get(CURSORS) or {}).get("pushed", "")
    keep = []
    for r in store.db.execute("SELECT id, status, updated_at, added_by_id, deleted FROM notes "
                              "WHERE space=?", (TEAM,)).fetchall():
        if r["deleted"]:
            continue
        if r["status"] in ("recording", "processing"):
            keep.append(r["id"])
        elif r["added_by_id"] and r["added_by_id"] == team.get("me_id") and r["updated_at"] > pushed:
            keep.append(r["id"])
    return keep


def forget(store) -> dict:
    """The person is no longer in the team (or is in another one): the
    team's copy here goes, with what is known of the team and how far its
    sync got. {"dropped", "kept"}."""
    keep = keep_when_forgetting(store)
    out = store.forget_space(TEAM, keep)
    store.set_settings({KEY: None, CURSORS: {}, UNCONFIRMED: None})
    return out


def for_page(note: dict, team: dict | None) -> dict:
    """The note as the Meetings page gets it: this computer's own columns
    (space, added_by, added_by_id) give way to its label. In place."""
    lab = label(note, team)
    for k in ("space", "added_by", "added_by_id"):
        note.pop(k, None)
    note.update(lab)
    return note


def may_delete(note: dict, team: dict | None) -> bool:
    """A team's meeting is deleted by the person who added it, or the team's
    owner: the service puts it back when anybody else tries. One nobody is
    named against here is the service's to judge."""
    if (note.get("space") or "") != TEAM or (team or {}).get("role") == "owner":
        return True
    by = note.get("added_by_id") or ""
    return not by or by == (team or {}).get("me_id", "")


def label(note: dict, team: dict | None) -> dict:
    """{"space", "team", "added_by", "added_by_me", "can_delete"} for a note,
    for the Meetings page; {} with no team and an own note."""
    if (note.get("space") or "") != TEAM:
        return {"space": "mine"} if team else {}
    me = (team or {}).get("me_id", "")
    return {"space": "team", "team": (team or {}).get("name", "") or "Your team",
            "added_by": note.get("added_by") or "",
            "added_by_me": bool(me) and note.get("added_by_id") == me,
            "can_delete": may_delete(note, team)}

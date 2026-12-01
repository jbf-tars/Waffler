"""Saved prompts: questions the person asks of any meeting, picked in Ask by
typing "/" and the start of the name.

A few come with Waffler (a follow-up email among them) and cannot be changed
or deleted. The person's own are kept on this computer in the meetings
settings (`saved_prompts`, a list of {id, name, prompt}); they do not sync.
Each has a `shortcut`, its name in lower case with dashes, which is what is
typed after "/".
"""
from __future__ import annotations

import re
import uuid

SETTING = "saved_prompts"
MAX_NAME, MAX_PROMPT, MAX_PROMPTS = 60, 2000, 50

BUILTIN = [
    {"id": "follow-up-email", "name": "Follow-up email",
     "prompt": "Write a short follow-up email I can send to the people in this meeting. Start with a subject "
               "line. Thank them briefly, then list what was agreed and who will do what, with any dates "
               "that were said. Plain and friendly, ready to paste, with nothing that was not said."},
    {"id": "my-actions", "name": "My actions",
     "prompt": "List what I said I would do, or was asked to do, in this meeting, with any dates. "
               "If there is nothing, say so."},
    {"id": "decisions", "name": "Decisions",
     "prompt": "List the decisions made in this meeting, each with the reason given and who made it."},
    {"id": "open-questions", "name": "Open questions",
     "prompt": "What was left unanswered or undecided in this meeting? List each point in one line."},
]


def shortcut(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def _flat(text) -> str:
    return " ".join(text.split()) if isinstance(text, str) else ""


def _own(store) -> list[dict]:
    raw = store.settings().get(SETTING)
    out = []
    for p in raw if isinstance(raw, list) else []:
        if isinstance(p, dict) and isinstance(p.get("id"), str) and _flat(p.get("name")) \
                and isinstance(p.get("prompt"), str) and p["prompt"].strip():
            out.append({"id": p["id"], "name": _flat(p["name"])[:MAX_NAME], "prompt": p["prompt"].strip()[:MAX_PROMPT]})
    return out


def listing(store) -> list[dict]:
    """Waffler's own first, then the person's, each with its shortcut."""
    return [{**p, "builtin": True, "shortcut": shortcut(p["name"])} for p in BUILTIN] + \
           [{**p, "builtin": False, "shortcut": shortcut(p["name"])} for p in _own(store)]


def save(store, name, prompt, prompt_id: str | None = None) -> dict:
    """Make or change one of the person's own. ValueError with a plain
    sentence when there is no name or no words, it is built in, or there are
    already MAX_PROMPTS."""
    name = _flat(name)[:MAX_NAME]
    prompt = (prompt if isinstance(prompt, str) else "").strip()[:MAX_PROMPT]
    if not name:
        raise ValueError("Give the prompt a name.")
    if not prompt:
        raise ValueError("Write what the prompt asks.")
    if prompt_id and any(p["id"] == prompt_id for p in BUILTIN):
        raise ValueError("Prompts that come with Waffler can't be changed. Make your own instead.")
    own = _own(store)
    if prompt_id and any(p["id"] == prompt_id for p in own):
        own = [{**p, "name": name, "prompt": prompt} if p["id"] == prompt_id else p for p in own]
    else:
        if len(own) >= MAX_PROMPTS:
            raise ValueError(f"You can keep up to {MAX_PROMPTS} prompts. Delete one first.")
        prompt_id = uuid.uuid4().hex
        own.append({"id": prompt_id, "name": name, "prompt": prompt})
    store.set_settings({SETTING: own})
    return next(p for p in listing(store) if p["id"] == prompt_id)


def delete(store, prompt_id: str) -> None:
    own = _own(store)
    if any(p["id"] == prompt_id for p in own):
        store.set_settings({SETTING: [p for p in own if p["id"] != prompt_id]})

"""The person's own note templates, made of sections.

A template is a name and a list of sections, each a heading and what goes
under it ("Decisions": "What was agreed, and why."). It is kept the way every
template always has been, as the plain instruction the notes' writer reads
(the templates table's `prompt`, which syncs to the person's other devices
unchanged), written so that it reads back into the same sections:

    Use these sections, in this order. Leave out a section nothing was said about.

    ### Decisions
    What was agreed, and why.

A template written as plain words (the built-in ones, or one made before
sections existed) reads back as one section with no heading, and is written
again exactly as it was.

One template is used for new meetings, whichever way they are started (the
Meetings page, Home's button, the hotkey): "General", unless the person picks
another (kept in the meetings settings as `default_template`).
"""
from __future__ import annotations

import re

DEFAULT = "general"
SETTING = "default_template"
INTRO = "Use these sections, in this order. Leave out a section nothing was said about."
MAX_NAME, MAX_SECTIONS, MAX_HEADING, MAX_INSTRUCTION = 80, 20, 80, 1000

_HEAD = re.compile(r"^### (.+)$")


def _flat(text) -> str:
    return " ".join(str(text).split()) if isinstance(text, str) else ""


def clean_sections(sections) -> list[dict]:
    """Sections as the page may send them, tidied: a heading on one line with
    no Markdown marks, an instruction with no line that could pass for a
    heading, nothing empty, nothing too long, at most MAX_SECTIONS."""
    out: list[dict] = []
    for s in sections if isinstance(sections, list) else []:
        if not isinstance(s, dict):
            continue
        heading = _flat(s.get("heading")).lstrip("#").strip()[:MAX_HEADING]
        raw = s.get("instruction") if isinstance(s.get("instruction"), str) else ""
        lines = [ln.rstrip() for ln in raw.replace("\r", "").split("\n")]
        instruction = "\n".join(ln.lstrip("#").strip() if ln.lstrip().startswith("#") else ln
                                for ln in lines).strip()[:MAX_INSTRUCTION]
        if heading or instruction:
            out.append({"heading": heading, "instruction": instruction})
        if len(out) == MAX_SECTIONS:
            break
    return out


def to_prompt(sections: list[dict]) -> str:
    sections = clean_sections(sections)
    if not any(s["heading"] for s in sections):
        return "\n\n".join(s["instruction"] for s in sections)
    blocks = [INTRO]
    for s in sections:
        blocks.append(f"### {s['heading']}\n{s['instruction']}".rstrip() if s["heading"] else s["instruction"])
    return "\n\n".join(blocks)


def from_prompt(prompt: str) -> list[dict]:
    text = (prompt or "").replace("\r", "").strip()
    if not any(_HEAD.match(ln) for ln in text.split("\n")):
        return [{"heading": "", "instruction": text}] if text else []
    if text.startswith(INTRO):
        text = text[len(INTRO):].lstrip("\n")
    sections: list[dict] = []
    cur: dict | None = None
    loose: list[str] = []
    for line in text.split("\n"):
        m = _HEAD.match(line)
        if m:
            if cur is None and "\n".join(loose).strip():
                sections.append({"heading": "", "instruction": "\n".join(loose).strip()})
            elif cur is not None:
                cur["instruction"] = "\n".join(cur["lines"]).strip()
                sections.append({"heading": cur["heading"], "instruction": cur["instruction"]})
            cur = {"heading": m.group(1).strip(), "lines": []}
        elif cur is None:
            loose.append(line)
        else:
            cur["lines"].append(line)
    if cur is not None:
        sections.append({"heading": cur["heading"], "instruction": "\n".join(cur["lines"]).strip()})
    return sections


def listing(store) -> dict:
    """{"templates": [... each with its "sections"], "default": id}."""
    return {"templates": [{**t, "sections": from_prompt(t["prompt"])} for t in store.templates()],
            "default": default_id(store)}


def _exists(store, template_id: str) -> bool:
    return any(t["id"] == template_id for t in store.templates())


def default_id(store) -> str:
    """The template new meetings get. Never one that has been deleted."""
    try:
        chosen = store.settings().get(SETTING)
        return chosen if isinstance(chosen, str) and chosen and _exists(store, chosen) else DEFAULT
    except Exception:  # noqa: BLE001
        return DEFAULT


def set_default(store, template_id: str) -> str:
    if not _exists(store, template_id):
        raise KeyError(template_id)
    store.set_settings({SETTING: template_id})
    return template_id


def save(store, name, sections, template_id: str | None = None) -> dict:
    """Make or change one of the person's own templates. ValueError with a
    plain sentence when there is no name, nothing in it, or it is built in."""
    name = _flat(name)[:MAX_NAME]
    sections = clean_sections(sections)
    if not name:
        raise ValueError("Give the template a name.")
    if not sections:
        raise ValueError("Add at least one section.")
    if template_id and any(t["id"] == template_id and t["builtin"] for t in store.templates()):
        raise ValueError("Built-in templates can't be changed. Make a copy instead.")
    return store.save_template(name, to_prompt(sections), template_id)

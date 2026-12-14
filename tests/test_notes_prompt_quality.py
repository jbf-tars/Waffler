"""The notes prompt asks for what a good meeting note has: proportion,
decisions, next steps only from what was said, the owner's typed notes kept."""
from src.meetings import llm, store


def test_prompt_rules_present():
    p = llm.NOTES_SYSTEM
    assert "Match the length to the meeting" in p
    assert "Call out decisions" in p
    assert "Next steps are only actions" in p
    assert "keep their points and their order" in p
    assert p.rstrip().endswith("then the notes.")


def test_local_rules_still_land_before_format():
    p = llm.notes_system("local")
    assert p.index("Next steps are only actions") < p.index("Never add a month") < p.index("Output format")


def test_general_template_has_decisions_and_next_steps():
    general = dict((t[0], t[2]) for t in store.BUILTIN_TEMPLATES)["general"]
    assert "Decisions" in general and "Next steps" in general


def test_notes_pass_prompt_to_backend():
    seen = {}
    def backend(system, messages):
        seen["s"], seen["u"] = system, messages[0]["content"]
        return "TITLE: Quick sync\n\n### Plan\n- Ship Friday"
    title, notes = llm.write_notes("Me: let's ship Friday.", "ship date", "x", {}, backend=backend)
    assert title == "Quick sync" and "Ship Friday" in notes
    assert "<my_notes>" in seen["u"] and "Call out decisions" in seen["s"]

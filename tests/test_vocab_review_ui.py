"""The review list on Settings, Words, and the line that says whether the
list is shared (ui/index.html, ui/logic.js, ui/app.js). The words are short
and plain: no exclamation marks, no jargon, never "Natter", nothing about
Plus. The section is hidden when empty; the navigation shows a count."""
import re

from test_ui_logic import js, needs_node, read

BANNED = ("natter", "plus", "!", "vocabulary item", "token", "fuzzy", "llm", "prompt")


def _plain(text):
    low = text.lower()
    for b in BANNED:
        assert b not in low, (b, text)
    assert len(text.split()) <= 14, text


def _section():
    html = read("index.html")
    start = html.index('id="secWords"')
    return html[start:html.index("</section>", start)]


def test_the_section_is_at_the_top_of_words_and_hidden_until_there_is_something():
    sec = _section()
    review = sec.index('id="vocabReview"')
    assert review < sec.index('class="vadd"')
    tag = sec[sec.rindex("<", 0, review):sec.index(">", review)]
    assert " hidden" in tag and 'aria-labelledby="vocabReviewTitle"' in tag
    assert '>To review<' in sec


def test_the_shared_line_is_one_short_note():
    sec = _section()
    m = re.search(r'<p class="s-note[^"]*" id="vocabShare"[^>]*>(.*?)</p>', sec)
    assert m and " hidden" in m.group(0)


def test_the_navigation_has_a_count_for_words():
    # Made by the page beside Words, so the navigation as written stays names only.
    app = read("app.js")
    body = app[app.index("function setVocabReviewCount"):]
    body = body[:body.index("\n}\n")]
    assert ".snav-item[data-sec=\"words\"]" in body and "snavWordsCount" in body
    assert "WL.vocabReviewCount(n)" in body and "el.hidden = !text" in body


@needs_node
def test_a_word_to_add_says_what_it_would_do():
    v = js('L.vocabReviewView({id: "add|siobhan", kind: "add", word: "Siobhan", heard: "shivon", '
           'sounds_like: ["shivon"], source: "journal"})')
    assert v["question"] == 'Add "Siobhan"?'
    assert v["detail"] == 'Heard "shivon", writes "Siobhan".'
    assert v["yes"] == "Add" and v["no"] == "Dismiss" and v["edit"] == "Edit"
    for t in (v["question"], v["detail"], v["yesLabel"], v["noLabel"]):
        _plain(t)


@needs_node
def test_a_name_from_a_meeting_says_where_it_came_from():
    v = js('L.vocabReviewView({kind: "add", word: "Siobhan", heard: "shivon", sounds_like: ["shivon"], '
           'source: "names"})')
    assert v["detail"] == 'A meeting wrote "shivon". It would write "Siobhan".'
    _plain(v["detail"])


@needs_node
def test_a_word_with_only_its_capitals_says_so():
    v = js('L.vocabReviewView({kind: "add", word: "PostHog", heard: "", sounds_like: [], source: "journal"})')
    assert v["detail"] == "Keeps the capitals as you wrote them."


@needs_node
def test_a_doubt_asks_keep_edit_or_remove():
    for why, detail in (("everyday", "They sound alike. Keep, edit, or remove."),
                        ("reverted", "You changed it back twice. Keep, edit, or remove."),
                        ("kept", 'Every "our" becomes Nour. Keep, edit, or remove.')):
        v = js('L.vocabReviewView({kind: "doubt", word: "Nour", heard: "our", why: %r, sounds_like: []})' % why)
        assert v["question"] == '"Nour" may be changing "our".'
        assert v["detail"] == detail
        assert v["yes"] == "Keep" and v["no"] == "Remove" and v["edit"] == "Edit"
        for t in (v["question"], v["detail"]):
            _plain(t)


@needs_node
def test_the_shared_line():
    assert js("L.vocabShareLine(true)") == "Shared with your other devices."
    assert js("L.vocabShareLine(false)") == "Only on this computer."


@needs_node
def test_more_and_the_count():
    assert js("L.vocabReviewMore(3)") == "3 more"
    assert js("L.vocabReviewMore(0)") == ""
    assert js("L.vocabReviewCount(0)") == ""
    assert js("L.vocabReviewCount(4)") == "4"
    assert js("L.vocabReviewCount(120)") == "99+"


def test_the_page_answers_through_the_bridge_and_never_changes_a_word_by_itself():
    app = read("app.js")
    assert "answer_vocab_review" in app and "get_vocab_review" in app
    body = app[app.index("function renderVocabReview"):]
    body = body[:body.index("\nfunction ", 10)]
    assert "set_vocab" not in body
    # The Journal's Dismiss is remembered by the review list too.
    drop = app[app.index("function _suggestionRow"):app.index("function _dropSuggestion")]
    assert "dismiss_vocab_suggestion" in drop

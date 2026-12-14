"""Live check of how the cloud clean-up lays out long dictations.

Runs tests/fixtures/format_cloud_transcripts.json through the real
OpenAIStyler with the user's own keys (read by src/config.py exactly as the
app reads them; a key is never printed) and scores each answer against a small
rubric. One call per fixture, so about 30 calls.

    python3 scripts/format_cloud_check.py [--out results.json] [--only email]

Not collected by pytest (the name does not start with test_).
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

FIXTURES = ROOT / "tests" / "fixtures" / "format_cloud_transcripts.json"
_LIST_RE = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*])\s+\S", re.M)
_NUM_RE = re.compile(r"^\s*\d{1,2}[.)]\s+\S", re.M)
_GREET_RE = re.compile(r"^(?:hi|hello|hey|dear)\b[^\n]{0,40},?\n\n", re.I)
_WORD = re.compile(r"[a-z']+")


def paragraphs(text):
    return [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def score(item, out):
    """Return (list of failure strings)."""
    fails = []
    raw = item["raw"]
    paras = paragraphs(out)
    kind = item["kind"]
    # prose paragraphs = those not made only of list lines or greeting/sign-off
    prose = [p for p in paras if not all(_LIST_RE.match(l) for l in p.splitlines() if l.strip())]
    if len(paras) < item.get("min_paragraphs", 1):
        fails.append(f"paragraphs {len(paras)} < {item['min_paragraphs']}")
    one_per_sentence = len(paras) >= 6 and len(paras) >= len(re.findall(r"[.!?](?:\s|$)", out)) * 0.8
    if one_per_sentence:
        fails.append("one paragraph per sentence")
    lst = item.get("list")
    if lst == "numbered" and not _NUM_RE.search(out):
        fails.append("no numbered list")
    if lst == "bullet" and not _LIST_RE.search(out):
        fails.append("no bullet list")
    if lst is None and _LIST_RE.search(out):
        fails.append("list invented")
    if kind == "email":
        if not _GREET_RE.match(out.strip()):
            fails.append("greeting not on its own line")
        if not re.search(r"\n\n[^\n]{2,40},\n[^\n]{2,40}$", out.strip()):
            fails.append("sign-off not on own lines")
    # nothing invented / dropped (content words, order-free)
    rw = _WORD.findall(raw.lower())
    ow = _WORD.findall(out.lower())
    fill = {"um", "uh", "like", "so", "okay", "right", "yeah", "just", "i", "and", "the", "a", "to",
            "it", "that", "of", "is", "we", "you", "this", "in", "for", "on", "be", "if", "so",
            "first", "second", "third", "fourth", "number", "one", "two", "three", "four"}
    rs, os_ = set(rw) - fill, set(ow) - fill
    new = os_ - set(rw)
    gone = rs - set(ow)
    if len(new) > max(3, len(os_) * 0.08):
        fails.append("invented words: " + ", ".join(sorted(new)[:8]))
    if len(gone) > max(4, len(rs) * 0.12):
        fails.append("dropped words: " + ", ".join(sorted(gone)[:8]))
    return fails


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--only", default="")
    ap.add_argument("--provider", default="", help="groq, openai or cerebras: ask only that one")
    args = ap.parse_args()

    import config  # noqa: F401  (loads the user's .env the way the app does)
    from style_openai import OpenAIStyler

    styler = OpenAIStyler(
        api_key=os.getenv("OPENAI_API_KEY", ""),
        groq_api_key=os.getenv("GROQ_API_KEY", ""),
        cerebras_api_key=os.getenv("CEREBRAS_API_KEY", ""),
        provider_order=[args.provider] if args.provider else None,
    )
    if os.getenv("GROQ_API_KEY"):
        styler.set_groq_key(os.environ["GROQ_API_KEY"])
    items = json.loads(FIXTURES.read_text(encoding="utf-8"))
    if args.only:
        items = [i for i in items if args.only in i["id"] or args.only == i["kind"]]
    results, bad = [], 0
    for item in items:
        out, usage = styler.style(item["raw"])
        fails = score(item, out)
        bad += bool(fails)
        results.append({"id": item["id"], "kind": item["kind"], "out": out,
                        "provider": usage.get("provider", "?"), "fails": fails})
        print(f"{item['id']:12} {usage.get('provider', '?'):12} paras={len(paragraphs(out)):2} "
              f"{'OK' if not fails else 'FAIL: ' + '; '.join(fails)}")
    print(f"\n{len(items) - bad}/{len(items)} pass")
    if args.out:
        Path(args.out).write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()

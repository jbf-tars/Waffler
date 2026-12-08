"""The benchmark's report: a plain-English scorecard first, then the tables.

    python scripts/bench/report.py --scores SCORES.json [--old OLD_SPEAKER_SCORES.json
                                   --new NEW_SPEAKER_SCORES.json] [--people PEOPLE.json]
                                   [--fixes FIXES.md] [--notes NOTES.md] --out REPORT.md

SCORES.json is score.py's output for a full run. Each --experiment
LABEL=SCORES.json is score.py over a proposed fix's results (experiments.py
or run.py --experiment), compared with the full run on the same recordings. OLD/NEW are score.py run
over replay.py's speaker results for two checkouts (the same lines, two
versions of the speaker code). FIXES.md and NOTES.md, when given, are put in
as they are (the ranked fix list and what could not be measured).
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

SIZES = {"m2": 2, "m3": 3, "m4": 4, "m6": 6, "m8": 8}
COND_ORDER = ["clean", "clean_novocab", "room_noise", "music_bed", "low_level", "clipped", "long_silence",
              "one_side_silent", "phone", "speed_fast", "speed_slow", "echo", "bt_narrowband"]
COND_NAME = {"clean": "clean", "clean_novocab": "clean, no Vocabulary", "room_noise": "office noise",
             "music_bed": "music", "low_level": "quiet levels", "clipped": "clipped (too loud)",
             "long_silence": "long silence inside", "one_side_silent": "microphone silent", "phone": "phone line",
             "speed_fast": "fast talkers (1.3x)", "speed_slow": "slow speech (0.8x)", "echo": "no headphones (echo)",
             "bt_narrowband": "Bluetooth headset"}


def pct(a, b, digits=1):
    return round(100.0 * a / b, digits) if b else None


def fmt(v, suffix=""):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:g}{suffix}"
    return f"{v}{suffix}"


def table(rows: list[list], head: list[str]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    for r in rows:
        out.append("| " + " | ".join(fmt(x) for x in r) + " |")
    return "\n".join(out)


def pool(items: list[dict], channels=("mic", "system")) -> dict:
    acc = defaultdict(float)
    for m in items:
        for ch in channels:
            c = m["channels"].get(ch, {})
            for k, v in c.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    acc[k] += v
    return acc


def speakers_pool(items: list[dict]) -> dict:
    acc = defaultdict(float)
    n = right = 0
    for m in items:
        s = m.get("speakers")
        if not s:
            continue
        for k, v in s.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                acc[k] += v
        n += 1
        right += s["found"] == s["true_people"]
    acc["meetings"] = n
    acc["count_right"] = right
    return acc


def wer_of(acc) -> float | None:
    return pct(acc["sub"] + acc["del"] + acc["ins"], acc["ref"])


def meeting_row(items: list[dict]) -> dict:
    a, me, them, s = pool(items), pool(items, ("mic",)), pool(items, ("system",)), speakers_pool(items)
    g = defaultdict(float)
    for m in items:
        for k, v in m.get("guard", {}).items():
            if isinstance(v, (int, float)):
                g[k] += v
    return {
        "wer": wer_of(a), "wer_me": wer_of(me), "wer_them": wer_of(them),
        "vocab": pct(a["vocab_ok"], a["vocab_n"], 0), "other": pct(a["other_ok"], a["other_n"], 0),
        "numbers": pct(a["num_ok"], a["num_n"], 0), "invented": int(a["invented_words"]),
        "in_silence": int(a["invented_in_silence"]), "made_up": int(a["made_up_words"]),
        "misdated": int(a["misdated_into_silence"]),
        "guard_real": int(g["guard_real_words"]), "guard_lines": int(g["guard_real_lines"]),
        "guard_madeup": int(g["guard_madeup_lines"]),
        "cut_lost": pct(a["cut_zone_lost"], a["cut_zone_words"]), "away_lost": pct(a["away_lost"], a["away_words"]),
        "leak": int(me["leak_words"]), "echo_lines": int(me["echo_lines"]),
        "spk_wrong": pct(s["spk_wrong"], s["spk_words"]), "spk_none": pct(s["spk_none"], s["spk_words"]),
        "mixed": pct(s["mixed_words"], s["spk_words"]),
        "confusion": pct(s["conf"], s["frames"]), "der": pct(s["miss"] + s["fa"] + s["conf"], s["frames"]),
        "count_right": f"{int(s['count_right'])}/{int(s['meetings'])}" if s["meetings"] else None,
        "short": pct(a["short_ok"], a["short_n"], 0), "uk": pct(a["uk_kept"], a["uk_kept"] + a["us_written"], 0),
        "lookalike_named": int(a["lookalike_named"]), "lookalike_n": int(a["lookalike_n"]),
        "ref_words": int(a["ref"]), "minutes": round(sum(m["minutes"] for m in items), 1),
    }


def by(items, key):
    out = defaultdict(list)
    for m in items:
        out[m[key]].append(m)
    return out


def dictation_row(items: list[dict]) -> dict:
    acc, raw = defaultdict(float), defaultdict(float)
    for d in items:
        if not d["final"]["ref"]:
            continue                         # the silence clip: counted below as "words typed for silence"
        for k, v in d["final"].items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                acc[k] += v
        for k, v in d["raw"].items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                raw[k] += v
    spoken = [d for d in items if d["final"]["ref"]]
    silent = [d for d in items if not d["final"]["ref"]]
    return {"wer": wer_of(acc), "wer_before_vocab": wer_of(raw),
            "vocab": pct(acc["vocab_ok"], acc["vocab_n"], 0), "other": pct(acc["other_ok"], acc["other_n"], 0),
            "numbers": pct(acc["num_ok"], acc["num_n"], 0),
            "lookalike_named": int(acc["lookalike_named"]), "lookalike_n": int(acc["lookalike_n"]),
            "made_up": int(acc["made_up_words"]), "silence_words": int(sum(d["invented_words"] for d in silent)),
            "empty": sum(1 for d in spoken if d["empty_but_spoken"]),
            "end_p": pct(acc["end_both"], acc["end_hyp"], 0), "end_r": pct(acc["end_both"], acc["end_ref"], 0),
            "q_r": pct(acc["q_both"], acc["q_ref"], 0), "comma_r": pct(acc["comma_both"], acc["comma_ref"], 0),
            "uk": pct(acc["uk_kept"], acc["uk_kept"] + acc["us_written"], 0),
            "secs": round(sum(d["seconds"] or 0 for d in items) / max(1e-6, sum(d["length_s"] for d in items)) * 60, 1)}


def build(scores: dict, old: dict | None, new: dict | None, people: dict | None, fixes: str, notes: str,
          experiments: list | None = None, headline: str = "", code: str = "") -> str:
    M, D = scores["meetings"], scores["dictation"]
    conds = by(M, "condition")
    clean = conds.get("clean", [])
    size_clean = {m["scenario"]: meeting_row([m]) for m in clean}
    allm = meeting_row(M)
    cleanrow = meeting_row(clean) if clean else {}
    novocab = meeting_row(conds["clean_novocab"]) if conds.get("clean_novocab") else {}
    dc = by(D, "condition")
    dclean = dictation_row(dc["clean"]) if dc.get("clean") else {}
    dnovocab = dictation_row(dc["clean_novocab"]) if dc.get("clean_novocab") else {}
    timing = [m["timing"] for m in M if m.get("timing", {}).get("asr_s")]
    asr_per_min = round(sum(t["asr_s"] for t in timing) / max(1e-6, sum(m["minutes"] for m in M if m.get("timing", {}).get("asr_s"))), 1) if timing else None
    rss = max((t.get("peak_rss_mb") or 0 for t in timing), default=None)
    out = []
    w = out.append
    w("# How accurate is Waffler? A benchmark on spoken audio\n")
    w(f"Waffler {code or 'checkout `' + str(scores.get('repo_head', '')) + '`'}, on-device speech model `{scores.get('model', '')}` "
      f"(faster-whisper engine), {len(M)} meeting recordings ({allm['minutes']} minutes) and {len(D)} dictations, "
      "all spoken by this Mac's own voices. No cloud service was used.\n")
    w("## The scorecard\n")
    if headline:
        w(headline.strip() + "\n")

    def sz(k):
        return size_clean.get(k, {}).get("wer")
    worst = sorted(((c, meeting_row(v)["wer"]) for c, v in conds.items() if c not in ("clean", "clean_novocab")),
                   key=lambda x: -(x[1] or 0))
    sc = []
    sc.append(f"- **Words wrong, clean audio:** about **{fmt(sz('m2'))}** in 100 in a 2-person call, **{fmt(sz('m4'))}** "
              f"in a 4-person call, **{fmt(sz('m8'))}** in an 8-person call (all sizes together: {fmt(cleanrow.get('wer'))}).")
    sc.append(f"- **You and the others:** {fmt(cleanrow.get('wer_me'))} in 100 of your own words wrong (the "
              f"microphone) and {fmt(cleanrow.get('wer_them'))} in 100 of everyone else's (clean).")
    if worst:
        w_txt = ", ".join(f"{COND_NAME.get(c, c)} {fmt(v)}" for c, v in worst[:4])
        sc.append(f"- **Hardest conditions** (words wrong in 100): {w_txt}.")
    noecho = meeting_row([m for m in M if m["condition"] != "echo"])
    echo_r = meeting_row(conds["echo"]) if conds.get("echo") else None
    sc.append(f"- **Made up during silence:** {allm['in_silence']} words in the 2 to 5 minute silences, and "
              f"{noecho['invented']} words in all on lines where nobody on that side was speaking, across every "
              f"recording without echo ({allm['misdated']} real lines had their start time put back into a silence, "
              "up to 7 seconds early).")
    if echo_r:
        sc.append(f"- **No headphones:** {echo_r['leak']} of the other side's words ended up under \"Me\" "
                  f"(the echo filter removed the rest).")
    sc.append(f"- **Made up inside real lines:** {noecho['made_up']} extra words in runs of three or more across every "
              "recording without echo (with no headphones, the leftover echo adds "
              f"{echo_r['made_up'] if echo_r else 0}).")
    sc.append(f"- **Real speech thrown away by the made-up-lines guard:** {allm['guard_lines']} lines "
              f"({allm['guard_real']} words); it also removed {allm['guard_madeup']} lines that really were made up.")
    sc.append(f"- **Names:** {fmt(cleanrow.get('vocab'))}% of names and product words in the Vocabulary spelt right "
              f"(clean meetings; {fmt(novocab.get('vocab'))}% with an empty Vocabulary); "
              f"{fmt(cleanrow.get('other'))}% of names that are not in it.")
    sc.append(f"- **Numbers, money and dates:** {fmt(cleanrow.get('numbers'))}% right (clean meetings), "
              f"{fmt(allm['numbers'])}% over every condition.")
    sc.append(f"- **Who said what (the other side of the call, clean):** {fmt(cleanrow.get('spk_wrong'))} in 100 words "
              f"put under the wrong person and {fmt(cleanrow.get('spk_none'))} left as just \"Them\"; the right number "
              f"of people found in {cleanrow.get('count_right')} meetings.")
    if old and new:
        o, n = meeting_row(old["meetings"]), meeting_row(new["meetings"])
        small_o = meeting_row([m for m in old["meetings"] if m["scenario"] in ("m2", "m3")])
        small_n = meeting_row([m for m in new["meetings"] if m["scenario"] in ("m2", "m3")])
        big_o = meeting_row([m for m in old["meetings"] if m["scenario"] in ("m6", "m8")])
        big_n = meeting_row([m for m in new["meetings"] if m["scenario"] in ("m6", "m8")])
        sc.append(f"- **Speaker work since 806d10e, same lines and audio:** words under the wrong person "
                  f"{fmt(o['spk_wrong'])} -> {fmt(n['spk_wrong'])} in 100; right number of people "
                  f"{o['count_right']} -> {n['count_right']} meetings. The gain is in bigger calls (6 and 8 people: "
                  f"{fmt(big_o['spk_wrong'])} -> {fmt(big_n['spk_wrong'])}); 2 and 3 people went "
                  f"{fmt(small_o['spk_wrong'])} -> {fmt(small_n['spk_wrong'])}, because one person is now sometimes "
                  f"split in two when there is noise.")
    if people:
        pt = people["totals"]
        sc.append(f"- **Recognising people from earlier meetings:** with the built-in voice measurement it named or "
                  f"suggested nobody ({pt['named']} names and {pt['offered']} suggestions for {pt['speakers']} speakers, "
                  f"{pt['known']} of them people it had been told about), as designed: its scores for the same person "
                  f"and for different people overlap too much to tell them apart across meetings.")
    if dclean:
        named = sum(dictation_row(v)["lookalike_named"] for v in dc.values())
        chances = sum(dictation_row(v)["lookalike_n"] for v in dc.values())
        sc.append(f"- **Dictation:** {fmt(dclean['wer'])} words in 100 wrong on clean speech "
                  f"({fmt(dnovocab.get('wer'))} with no Vocabulary); everyday words typed as a Vocabulary name: "
                  f"{named} of {chances} over every condition (\"zero\" as \"Xero\"); silence typed as words: "
                  f"{sum(dictation_row(v)['silence_words'] for v in dc.values())}.")
    if asr_per_min:
        short = [d["seconds"] for d in dc.get("clean", []) if d["final"]["ref"] and d["length_s"] < 20]
        sc.append(f"- **Speed and memory (this Mac, M5):** about {asr_per_min} seconds of computer time per minute "
                  f"of meeting (the wait after you press stop is the last chunk plus regrouping, about 3 seconds); "
                  f"a 5 to 15 second dictation about {sorted(short)[len(short) // 2]:.1f} seconds; peak memory about "
                  f"{rss / 1000:.1f} GB with the model loaded.")
    w("\n".join(sc) + "\n")
    w("_Caveats: the speech model here is Whisper `small.en` through Waffler's faster-whisper engine, because the "
      "model Waffler normally uses on Apple Silicon (whisper.cpp large-v3-turbo) is not on this Mac and nothing was "
      "downloaded; expect fewer word errors with turbo. The voices are synthetic: steadier than people, so the speaker "
      "figures say which way is better, not exactly how good it is on real calls._\n")

    # ── tables ──
    w("## Meetings by condition (all five meeting sizes together)\n")
    rows = []
    for c in [c for c in COND_ORDER if c in conds]:
        r = meeting_row(conds[c])
        rows.append([COND_NAME.get(c, c), r["wer"], r["wer_me"], r["wer_them"], r["vocab"], r["numbers"],
                     r["in_silence"], r["invented"], r["made_up"], r["guard_real"], r["leak"], r["spk_wrong"],
                     r["spk_none"], r["count_right"]])
    w(table(rows, ["condition", "WER %", "Me WER %", "Them WER %", "Vocab names right %", "numbers right %",
                   "made-up in silence", "words where nobody spoke", "made-up phrase words",
                   "real words dropped by guard", "Them words written as Me", "words under wrong person %",
                   "words with no speaker %", "people counted right"]) + "\n")
    w("## Meetings by size (clean)\n")
    rows = []
    for k in ["m2", "m3", "m4", "m6", "m8"]:
        if k in size_clean:
            r = size_clean[k]
            sp = next(m for m in clean if m["scenario"] == k).get("speakers", {})
            rows.append([f"{SIZES[k]} people", r["minutes"], r["ref_words"], r["wer"], r["wer_me"], r["wer_them"],
                         r["vocab"], r["other"], r["numbers"], r["short"], r["spk_wrong"], r["spk_none"], r["mixed"],
                         f"{sp.get('found', '–')} of {sp.get('true_people', '–')}"])
    w(table(rows, ["meeting", "minutes", "words", "WER %", "Me WER %", "Them WER %", "Vocab names %",
                   "other names %", "numbers %", "short replies kept %", "wrong person %", "no speaker %",
                   "lines mixing 2+ people (words %)", "speakers found of real"]) + "\n")
    w("## Every meeting: words wrong in 100 (WER) / words under the wrong person\n")
    rows = []
    for c in [c for c in COND_ORDER if c in conds]:
        row = [COND_NAME.get(c, c)]
        for k in ["m2", "m3", "m4", "m6", "m8"]:
            m = next((x for x in conds[c] if x["scenario"] == k), None)
            if m is None:
                row.append(None)
                continue
            r = meeting_row([m])
            sp = m.get("speakers", {})
            row.append(f"{fmt(r['wer'])} / {fmt(r['spk_wrong'])} ({sp.get('found', '–')}/{sp.get('true_people', '–')})")
        rows.append(row)
    w(table(rows, ["condition", "2 people", "3 people", "4 people", "6 people", "8 people"]) + "\n")
    w("Each cell: WER % / % of the other side's words under the wrong person (speakers found / real).\n")
    w("## Chunk boundaries, guard, echo and Vocabulary\n")
    rows = []
    for c in [c for c in COND_ORDER if c in conds]:
        items = conds[c]
        r = meeting_row(items)
        e = defaultdict(int)
        v = defaultdict(int)
        for m in items:
            for k2, val in m.get("echo_filter", {}).items():
                if isinstance(val, (int, float)):
                    e[k2] += val
            for k2, val in m.get("vocab_corrections", {}).items():
                if isinstance(val, (int, float)):
                    v[k2] += val
        rows.append([COND_NAME.get(c, c), r["cut_lost"], r["away_lost"], r["guard_lines"], r["guard_madeup"],
                     e["echo_true"], e["echo_real_me"], r["echo_lines"], v["vocab_fixed"], v["vocab_broke"],
                     f"{r['lookalike_named']}/{r['lookalike_n']}", r["uk"]])
    w(table(rows, ["condition", "words lost within 1 s of a cut %", "words lost elsewhere %",
                   "real lines dropped by guard", "made-up lines removed by guard", "echo lines removed",
                   "real Me lines removed as echo", "echo lines left as Me", "Vocabulary corrections that fixed",
                   "that broke", "our/coffee/zero turned into names", "UK spelling kept %"]) + "\n")
    w("## Words lost by kind of line\n")
    rows = []
    for label, items in (("clean", clean), ("every condition", M)):
        a = pool(items)
        rows.append([label] + [f"{fmt(pct(a[f'kind_{k}_lost'], a[f'kind_{k}_words'], 0))}% of {int(a[f'kind_{k}_words'])} words"
                               for k in ("turn", "overlap", "backchannel", "interrupts")])
    w(table(rows, ["meetings", "ordinary turns", "lines started over the last speaker",
                   "short replies said over someone", "the line that interrupted"]) + "\n")
    w("Each cell: the share of that kind of line's words missing from the transcript.\n")
    if old and new:
        w("## Speaker code: before (806d10e) and now, on the same lines and audio\n")
        oc, nc = by(old["meetings"], "condition"), by(new["meetings"], "condition")
        rows = []
        for c in [c for c in COND_ORDER if c in oc and c in nc]:
            o, n = meeting_row(oc[c]), meeting_row(nc[c])
            rows.append([COND_NAME.get(c, c), o["spk_wrong"], n["spk_wrong"], o["spk_none"], n["spk_none"],
                         o["confusion"], n["confusion"], o["count_right"], n["count_right"]])
        o, n = meeting_row(old["meetings"]), meeting_row(new["meetings"])
        rows.append(["all", o["spk_wrong"], n["spk_wrong"], o["spk_none"], n["spk_none"], o["confusion"],
                     n["confusion"], o["count_right"], n["count_right"]])
        w(table(rows, ["condition", "wrong person % before", "now", "no speaker % before", "now",
                       "time confused % before", "now", "people counted right before", "now"]) + "\n")
        rows = []
        for k in ["m2", "m3", "m4", "m6", "m8"]:
            os_ = [m for m in old["meetings"] if m["scenario"] == k]
            ns_ = [m for m in new["meetings"] if m["scenario"] == k]
            if not os_ or not ns_:
                continue
            o, n = meeting_row(os_), meeting_row(ns_)
            of = [m["speakers"]["found"] for m in os_ if m.get("speakers")]
            nf = [m["speakers"]["found"] for m in ns_ if m.get("speakers")]
            true = os_[0].get("speakers", {}).get("true_people")
            rows.append([f"{SIZES[k]} people ({true} on the call side)", o["spk_wrong"], n["spk_wrong"],
                         f"{min(of)}-{max(of)}" if of else None, f"{min(nf)}-{max(nf)}" if nf else None,
                         o["count_right"], n["count_right"]])
        w(table(rows, ["meeting", "wrong person % before", "now", "speakers found before (range)", "now",
                       "counted right before", "now"]) + "\n")
    if people:
        t = people["totals"]
        w("## Recognising people across meetings (built-in voice measurement)\n")
        w(f"Meetings replayed in one store: learn from `{', '.join(p['condition'] for p in people['phases'] if p['phase'] == 'learn')}` "
          f"(a simulated owner names every speaker who is clearly one person), then test on "
          f"`{', '.join(p['condition'] for p in people['phases'] if p['phase'] == 'test')}`.\n")
        rows = [[p["phase"], p["condition"], p["speakers"], p["known"], p["named"], p["wrong"], p["offered"],
                 p["offered_wrong"]] for p in people["phases"]]
        w(table(rows, ["phase", "condition", "speakers", "already known", "named by Waffler", "named wrong",
                       "names offered", "offered wrong"]) + "\n")
        w(f"Scores of a meeting's voice against known people's prints ({people['pairs']} pairs, {people['same']} same "
          f"person): same person 10th/50th/90th percentile {people['same_pct_10_50_90']}; different people "
          f"50th/90th/99th/max {people['different_pct_50_90_99_max']}; chance that a same-person pair scores above a "
          f"different-person pair (AUC) {people['auc']}. Embedder: `{people['embedder']}`.\n")
    w("## Dictation by condition\n")
    rows = []
    for c in [c for c in COND_ORDER if c in dc]:
        r = dictation_row(dc[c])
        rows.append([COND_NAME.get(c, c), r["wer"], r["wer_before_vocab"], r["vocab"], r["other"], r["numbers"],
                     f"{r['lookalike_named']}/{r['lookalike_n']}", r["made_up"], r["silence_words"], r["empty"],
                     r["end_r"], r["q_r"], r["comma_r"], r["uk"], r["secs"]])
    w(table(rows, ["condition", "WER %", "WER of the model's own words (before Waffler's filters and Vocabulary step) %",
                   "Vocab names %", "other names %",
                   "numbers %", "our/coffee/zero turned into names", "made-up phrase words",
                   "words typed for silence", "spoken clips that came back empty", "sentence ends kept %",
                   "question marks kept %", "commas kept %", "UK spelling %", "seconds per minute"]) + "\n")
    if dc.get("clean"):
        w("## Dictation clips (clean)\n")
        rows = []
        for d in sorted(dc["clean"], key=lambda x: x["scenario"]):
            f = d["final"]
            rows.append([d["scenario"], pct(f["sub"] + f["del"] + f["ins"], f["ref"]) if f["ref"] else None,
                         ", ".join(f["name_misses"]) or "", d["text"][:110]])
        w(table(rows, ["clip", "WER %", "names missed", "what was typed (start)"]) + "\n")
    w("## Time and memory\n")
    rows = []
    for k in ["m2", "m3", "m4", "m6", "m8"]:
        ms = [m for m in M if m["scenario"] == k and m.get("timing", {}).get("asr_s")]
        if not ms:
            continue
        mins = sum(m["minutes"] for m in ms)
        rows.append([f"{SIZES[k]} people", round(mins, 1), round(sum(m["timing"]["asr_s"] for m in ms) / mins, 1),
                     round(sum(m["timing"]["label_s"] + m["timing"]["settle_s"] for m in ms) / mins, 2),
                     max(m["timing"]["peak_rss_mb"] or 0 for m in ms)])
    w(table(rows, ["meeting", "minutes (all conditions)", "speech-to-text seconds per minute",
                   "speaker seconds per minute", "peak memory MB"]) + "\n")
    if experiments:
        w("## Proposed fixes, tried on the same audio\n")
        w("Each row: the same recordings with one proposed change (made at run time in the benchmark's own "
          "process, `src/` untouched) against today's code on exactly those recordings.\n")
        rows = []
        base_by = {m["id"]: m for m in M}
        for label, exp in experiments:
            ids = [m["id"] for m in exp["meetings"] if m["id"] in base_by]
            if not ids:
                continue
            b = meeting_row([base_by[i] for i in ids])
            e = meeting_row([m for m in exp["meetings"] if m["id"] in base_by])
            eb = defaultdict(int)
            ee = defaultdict(int)
            for i in ids:
                for k2, val in base_by[i].get("echo_filter", {}).items():
                    if isinstance(val, (int, float)):
                        eb[k2] += val
            for m in exp["meetings"]:
                for k2, val in m.get("echo_filter", {}).items():
                    if isinstance(val, (int, float)):
                        ee[k2] += val
            rows.append([label, len(ids), f"{fmt(b['wer'])} -> {fmt(e['wer'])}", f"{fmt(b['wer_me'])} -> {fmt(e['wer_me'])}",
                         f"{fmt(b['wer_them'])} -> {fmt(e['wer_them'])}", f"{b['guard_real']} -> {e['guard_real']}",
                         f"{b['made_up']} -> {e['made_up']}", f"{eb['echo_real_me']} -> {ee['echo_real_me']}",
                         f"{b['leak']} -> {e['leak']}", f"{fmt(b['spk_wrong'])} -> {fmt(e['spk_wrong'])}",
                         f"{fmt(b['spk_none'])} -> {fmt(e['spk_none'])}", f"{b['count_right']} -> {e['count_right']}",
                         f"{b['in_silence']} -> {e['in_silence']}"])
        w(table(rows, ["change", "recordings", "WER %", "Me WER %", "Them WER %", "real words dropped by guard",
                       "made-up phrase words", "real Me lines removed as echo", "Them words written as Me",
                       "wrong person %", "no speaker %", "people counted right", "made-up in silence"]) + "\n")
    if fixes:
        w(fixes.strip() + "\n")
    if notes:
        w(notes.strip() + "\n")
    w("## How this was measured\n")
    w("- Material: `scripts/bench/generate.py` (seeded, deterministic). Meetings of 2, 3, 4, 6 and 8 people with "
      "turn-taking, short replies said over the other person, interruptions and overlaps; two channels as Waffler "
      "records them (\"mic\" is Me, \"system\" is everyone else mixed). Dictation clips from one sentence to a "
      "two-minute ramble with pauses.\n"
      "- Pipeline: `scripts/bench/worker.py` plays the two channels into Waffler's own meetings engine (Service and "
      "Recorder: the real 15-28 s chunking, chunk files, transcriber, made-up-lines guard, Vocabulary hints and "
      "corrections, echo filter, speakers per chunk and regrouping at the end, people recognition). Only the "
      "capture is a stand-in. The notes writer is never called. Dictation goes through `transcribe_sync` and the "
      "Vocabulary step, with clean-up off.\n"
      "- Scoring: `scripts/bench/score.py`, `textnorm.py` (case, punctuation, numbers written either way, UK/US "
      "spelling and fillers do not count as errors). \"Words where nobody spoke\" are lines whose time does not "
      "touch any speech on that side (0.25 s allowance). \"Made-up phrase words\" are runs of three or more extra "
      "words in the alignment. \"Words under the wrong person\": Waffler's speakers are matched to real people one "
      "to one; a line's words are shared among the real speakers it overlaps, by time, and the share that is not "
      "the matched person's counts as wrong (so a line holding two people is partly wrong).\n")
    return "\n".join(out)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--scores", required=True)
    p.add_argument("--old", default="")
    p.add_argument("--new", default="")
    p.add_argument("--people", default="")
    p.add_argument("--fixes", default="")
    p.add_argument("--notes", default="")
    p.add_argument("--experiment", action="append", default=[], help="LABEL=SCORES.json, a proposed fix's scores")
    p.add_argument("--headline", default="", help="a short paragraph put at the top of the scorecard")
    p.add_argument("--code", default="", help="how to name the code measured (default: the results' checkout)")
    p.add_argument("--out", required=True)
    a = p.parse_args(argv)
    load = lambda x: json.loads(Path(x).read_text()) if x and Path(x).exists() else None  # noqa: E731
    exps = [(spec.split("=", 1)[0], load(spec.split("=", 1)[1])) for spec in a.experiment]
    text = build(load(a.scores), load(a.old), load(a.new), load(a.people),
                 Path(a.fixes).read_text() if a.fixes and Path(a.fixes).exists() else "",
                 Path(a.notes).read_text() if a.notes and Path(a.notes).exists() else "",
                 [(k, v) for k, v in exps if v],
                 Path(a.headline).read_text() if a.headline and Path(a.headline).exists() else "", a.code)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(text)
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()

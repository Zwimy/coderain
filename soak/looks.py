"""The looks a story itself establishes, and what the canon reader holds of them (D-093).

`python -m soak looks SAVE_DIR [--out DIR]` works on a COPY of a save. For stories where nobody's looks were written down,
the truth is the first colour the story gives each character's hair or eyes (D-034, D-036). This replaces the scorer used
for those entries, which lived outside the repo and once counted a creature's glowing eyes as a character's (D-039).

A sentence counts only when it is clearly about that character:
  * quoted speech is left out;
  * "Odile's raven hair" or "the raven hair of Odile" is theirs;
  * "her / his / their ... hair" is theirs only when the sentence names exactly one character, before the word;
  * "its" eyes belong to no one, and "eyes like green glass" is a comparison, not a colour.
Anything else with a hair or eye colour is counted as unattributed, never guessed. It is a measuring tool, not part of the
engine: it prints counts and values, and the report (kept outside the repo) quotes each first sentence so a person can check
the tool before believing it.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from canon.shape import _COLOURS

SLOTS = {"hair": "identity.hair", "eyes": "identity.eyes"}
OWNERS = frozenset({"her", "his", "their"})
# One colour under several words, per slot, so "raven" then "black" is agreement.
_SAME = {"gray": "grey", "jet": "black", "ebony": "black", "raven": "black", "onyx": "black", "obsidian": "black",
         "ashen": "grey", "ash": "grey", "charcoal": "grey", "slate": "grey", "steel": "grey", "pewter": "grey",
         "smoky": "grey", "smoke": "grey", "iron": "grey", "chestnut": "brown", "chocolate": "brown", "mahogany": "brown",
         "brunette": "brown", "azure": "blue", "sapphire": "blue", "cobalt": "blue", "navy": "blue", "emerald": "green",
         "jade": "green", "olive": "green", "silvery": "silver", "blond": "blonde"}
_HAIR_SAME = {"copper": "red", "ginger": "red", "auburn": "red", "crimson": "red", "scarlet": "red", "rust": "red",
              "rusty": "red", "golden": "blonde", "gold": "blonde", "flaxen": "blonde", "platinum": "blonde",
              "straw": "blonde", "honey": "blonde"}
_QUOTED = re.compile(r"[\"“][^\"“”]*[\"”]")
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_WORD = re.compile(r"[A-Za-z][A-Za-z’'-]*")
BACK, AFTER = 6, 7


def norm(colour: str, slot: str) -> str:
    c = colour.lower()
    if slot == "hair":
        c = _HAIR_SAME.get(c, c)
    return _SAME.get(c, c)


def _colour(word: str) -> str:
    """The colour in a word ("storm-grey" -> "grey"), or ""."""
    return next((p for p in reversed(word.lower().split("-")) if p in _COLOURS), "")


def _names(characters) -> list[tuple[list[str], str]]:
    """(the words of a way a character is named, slug), longest first, leaving out any shared by two characters."""
    from coderain.voices import _names as ways            # importing coderain is safe only once the isolated home is set
    return [(n.lower().split(), s) for n, s in ways(characters)]


def _mentions(tokens: list[str], names) -> list[tuple[int, int, str]]:
    """(start, end, slug) of each naming in the sentence's lower-case words, a possessive's "'s" ignored."""
    bare = [re.sub(r"(’s|'s)$", "", t) for t in tokens]
    out, taken = [], set()
    for words, slug in names:
        n = len(words)
        for i in range(len(bare) - n + 1):
            if bare[i:i + n] == words and not taken & set(range(i, i + n)):
                out.append((i, i + n, slug))
                taken |= set(range(i, i + n))
    return sorted(out)


def sentence_looks(sentence: str, names) -> list[tuple[str, str, str]]:
    """[(slug or "", slot, colour)] for the hair and eye colours one sentence of narration states."""
    words = _WORD.findall(sentence)
    low = [w.lower() for w in words]
    named = _mentions(low, names)
    out = []
    for k, w in enumerate(low):
        slot = "hair" if w == "hair" else "eyes" if w in ("eyes", "eye") else ""
        if not slot:
            continue
        found, owner_at = "", -1
        for j in range(k - 1, max(-1, k - 1 - BACK), -1):           # "her cropped grey hair", "Odile's raven hair"
            t = low[j]
            if t in OWNERS or t == "its" or t.endswith(("'s", "’s")):
                owner_at = j
                break
        between = low[owner_at + 1:k] if owner_at >= 0 else low[max(0, k - 4):k]
        found = next((c for c in (_colour(t) for t in reversed(between)) if c), "")
        if not found:                                                # "her eyes were a pale grey"
            tail = low[k + 1:k + 1 + AFTER]
            if tail and tail[0] in ("was", "were", "is", "are", "had", "have", "still", "now", "a", "an", "the", "gone", "as"):
                for i, t in enumerate(tail):
                    if t in ("like", "and", "but", "as") and not (t == "as" and i + 2 < len(tail) and tail[i + 2] == "as"):
                        break
                    if _colour(t):
                        found = _colour(t)
                        break
        if not found:
            continue
        slug = ""
        if owner_at >= 0 and low[owner_at] == "its":
            continue                                                 # a thing's, never a character's
        if owner_at >= 0 and low[owner_at].endswith(("'s", "’s")):
            slug = next((s for a, b, s in named if b == owner_at + 1), "")
        elif len(low) > k + 2 and low[k + 1] == "of":                # "the grey eyes of Corin Hale"
            slug = next((s for a, _b, s in named if a == k + 2), "")
        elif owner_at >= 0:                                          # her / his / their
            people = {s for _a, _b, s in named}
            if len(people) == 1 and any(a < owner_at for a, _b, _s in named):
                slug = next(iter(people))
        out.append((slug, slot, found))
    return out


def analyse(turns: list[dict], characters) -> dict:
    """What the narration establishes: per character and slot the first colour and its turn, and how later statements
    agree with it; and how many colour statements belong to nobody the tool can name."""
    names = _names(characters)
    looks: dict[str, dict] = {}
    unattributed = 0
    for i, t in enumerate(turns, 1):
        if t.get("role") != "narrator":
            continue
        for sentence in _SENTENCE.split(_QUOTED.sub(" ", str(t.get("text", "")))):
            for slug, slot, colour in sentence_looks(sentence, names):
                if not slug:
                    unattributed += 1
                    continue
                here = looks.setdefault(slug, {})
                if slot not in here:
                    here[slot] = {"colour": colour, "norm": norm(colour, slot), "turn": i, "sentence": sentence.strip()[:300],
                                  "later_agree": 0, "later_differ": []}
                elif norm(colour, slot) == here[slot]["norm"]:
                    here[slot]["later_agree"] += 1
                else:
                    here[slot]["later_differ"].append({"turn": i, "colour": colour})
    return {"looks": looks, "unattributed": unattributed}


def compare(result: dict, characters, ledger) -> dict:
    """Each established look against the reader's ledger: held with the same colour, held with another, or not held.
    `ledger` is a canon projection, or None when the save has no ledger."""
    titles = {e.slug: [e.title.lower(), *(a.lower() for a in e.aliases)] for e in characters}
    totals = {"established": 0, "held": 0, "agree": 0, "differ": 0,
              "later_agree": 0, "later_differ": 0, "unattributed": result["unattributed"]}
    for slug, slots in result["looks"].items():
        ids = []
        if ledger is not None:
            want = set(titles.get(slug, [])) | {slug}
            ids = [k for k, e in ledger.entities.items()
                   if k in want or {e["name"].lower(), *(a.lower() for a in e["aliases"])} & want]
        for slot, look in slots.items():
            totals["established"] += 1
            totals["later_agree"] += look["later_agree"]
            totals["later_differ"] += len(look["later_differ"])
            held = next((v for v in (ledger.current(k, SLOTS[slot]) for k in ids) if v is not None), None) if ids else None
            look["ledger"] = None if held is None else str(held)
            if held is None:
                look["verdict"] = "not held"
                continue
            totals["held"] += 1
            colours = {norm(_colour(w), slot) for w in _WORD.findall(str(held)) if _colour(w)}
            look["verdict"] = "agrees" if look["norm"] in colours else "differs"
            totals["agree" if look["verdict"] == "agrees" else "differ"] += 1
    return {**result, "totals": totals, "ledger": ledger is not None}


def summary(report: dict) -> str:
    t = report["totals"]
    lines = [f"looks the story establishes: {t['established']}",
             f"later statements: {t['later_agree']} agree with the first, {t['later_differ']} differ",
             f"hair or eye colours the tool could not give to one character: {t['unattributed']}"]
    if report["ledger"]:
        lines.append(f"the reader holds {t['held']} of them: {t['agree']} agree, {t['differ']} differ")
    else:
        lines.append("this save has no canon ledger, so nothing is compared")
    for slug, slots in sorted(report["looks"].items()):
        for slot, look in sorted(slots.items()):
            said = f"  {slug} {slot}: {look['colour']} (turn {look['turn']})"
            if report["ledger"]:
                said += f", ledger: {look.get('ledger') or '-'} [{look['verdict']}]"
            lines.append(said)
    return "\n".join(lines)


def run_looks(store, save_dir: Path, out: Path) -> dict:
    from canon.store import Store
    characters = store.entries("characters.md")
    kept = save_dir / "canon" / "ledger"                  # where the shadow keeps it (canon_shadow._store)
    ledger = Store(kept).canon if kept.is_dir() else None
    report = compare(analyse(store.turns(), characters), characters, ledger)
    out.mkdir(parents=True, exist_ok=True)
    (out / "looks.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return report

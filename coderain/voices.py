"""How each character talks, shown by lines they said (D-090, plan phase 4 "voice anchors").

Two sources. The author's own sample lines live on the character's card (`voice_lines:`, edited in the character editor); the
card carries them to the writer like any other detail. With `memory.voice_lines` on, lines the character said in the story
are also picked, by code, with no model call, and shown beside the cards in play.

A line is picked only when the narration names its speaker right beside it ("...," Hollis says / says Hollis / Hollis says,
"..."). A pronoun is never followed: working out who "she" is has been the way readings went wrong before (D-024). The
picked set changes slowly: it fills with the first lines, and after that at most one line is swapped per REFRESH_TURNS, so a
voice that drifts cannot quickly become its own example. It is worked out from the transcript each time, so undo, retry and
branches need no bookkeeping.
"""
from __future__ import annotations

import re

from . import charmemory
from .memory import Entry, name_key

ATTR = "voice_lines"             # on the card, " | " between lines
KEPT = 6                         # picked lines per character, the author's taking slots first
REFRESH_TURNS = 100
RECENT_TURNS = 12                # the newest turns are in the prompt word for word already
MIN_CHARS, MAX_CHARS = 8, 200
SECTION_CHARS = 1500
SECTION_TITLE = "How the people here talk (keep each voice like these lines they said, without repeating them)"

_VERBS = ("says", "said", "asks", "asked", "replies", "replied", "answers", "answered", "whispers", "whispered", "mutters",
          "muttered", "murmurs", "murmured", "shouts", "shouted", "calls", "called", "snaps", "snapped", "adds", "added",
          "continues", "continued", "growls", "growled", "hisses", "hissed", "tells", "told", "sighs", "sighed", "yells",
          "yelled", "grumbles", "grumbled", "insists", "insisted", "admits", "admitted")
_VERB = "(?:" + "|".join(_VERBS) + ")"
_QUOTE = re.compile(r"[\"“]([^\"“”\n]{2,400})[\"”]")


def authored(e: Entry) -> list[str]:
    """The author's own lines on the card."""
    return [x for x in (" ".join(p.split()).strip() for p in str(e.attrs.get(ATTR, "")).split("|")) if x][:KEPT]


def _names(characters: list[Entry]) -> list[tuple[str, str]]:
    """(a way the narration may write a name, slug), longest first: titles, aliases and name words only one character has."""
    seen: dict[str, set[str]] = {}
    for e in characters:
        for n in (e.title, *e.aliases):
            if n.strip():
                seen.setdefault(n.strip(), set()).add(e.slug)
    for word, slug in charmemory._distinct_words(characters).items():
        written = next((w for n in _all_names(characters, slug) for w in n.split() if name_key(w) == word), "")
        if written:
            seen.setdefault(written, set()).add(slug)
    return sorted(((n, next(iter(s))) for n, s in seen.items() if len(s) == 1), key=lambda p: -len(p[0]))


def _all_names(characters: list[Entry], slug: str) -> list[str]:
    return [n for e in characters if e.slug == slug for n in (e.title, *e.aliases)]


def spoken(text: str, names: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """[(slug, line)] for the quoted lines in `text` whose speaker is named right beside them."""
    if not names:
        return []
    any_name = "|".join(re.escape(n) for n, _s in names)
    who, who2 = f"(?P<who>{any_name})", f"(?P<who2>{any_name})"
    after = re.compile(rf"^\s*(?:{who}\s+{_VERB}\b|{_VERB}\s+{who2}\b)")
    before = re.compile(rf"(?<![\w'’]){who}\s+{_VERB}\b[^.!?\"“”\n]{{0,40}}[,:]\s*$")
    by_name = {n: s for n, s in names}
    out = []
    for m in _QUOTE.finditer(text):
        line = m.group(1).strip()
        tail = text[m.end():m.end() + 80]
        head = text[max(0, m.start() - 120):m.start()]
        found = after.match(tail) if line[-1:] in ",!?…" or line.endswith("...") else None
        if found is None:
            found = before.search(head)
        if found is None:
            continue
        name = found.group("who") or found.groupdict().get("who2")
        slug = by_name.get(name or "")
        if line.endswith(","):
            line = line[:-1] + "."
        if slug and MIN_CHARS <= len(line) <= MAX_CHARS:
            out.append((slug, " ".join(line.split())))
    return out


def picked(turns: list[dict], characters: list[Entry]) -> dict[str, list[str]]:
    """{slug: lines} picked from the story, leaving out the newest turns."""
    names = _names(characters)
    slots: dict[str, list[tuple[int, str]]] = {}
    refreshed: dict[str, int] = {}
    for i, t in enumerate(turns[:max(0, len(turns) - RECENT_TURNS)], 1):
        if t.get("role") != "narrator":
            continue
        for slug, line in spoken(str(t.get("text", "")), names):
            have = slots.setdefault(slug, [])
            if any(charmemory.same_memory(charmemory.Memory(line), charmemory.Memory(x)) for _i, x in have):
                continue
            if len(have) < KEPT:
                have.append((i, line))
                refreshed[slug] = i
            elif i - refreshed[slug] >= REFRESH_TURNS:
                have.pop(0)
                have.append((i, line))
                refreshed[slug] = i
    return {slug: [x for _i, x in have] for slug, have in slots.items()}


def section(turns: list[dict], characters: list[Entry], in_play: list[Entry]) -> str:
    """Picked lines of the characters in play, the author's own lines taking slots first (they are on the card already)."""
    lines = picked(turns, characters)
    out: list[str] = []
    used = 0
    for e in in_play:
        room = KEPT - len(authored(e))
        said = [x for x in lines.get(e.slug, []) if x not in authored(e)][-room:] if room > 0 else []
        if not said:
            continue
        block = f"{e.title} has said:\n" + "\n".join(f'- "{x}"' for x in said)
        if used + len(block) > SECTION_CHARS:
            continue
        out.append(block)
        used += len(block) + 2
    return "\n\n".join(out).replace("<!--", "<" + charmemory._ZW + "!--")

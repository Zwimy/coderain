"""Markdown-as-source-of-truth memory store + queryable index.

A story is a folder of .md files (see templates.py). This module reads/writes
those files, parses registry entries, manages the transcript, builds an in-memory
index for smart retrieval, and assembles the per-turn context for the narrator.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import time
import uuid
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import templates
from .macros import expand_macros, has_volatile_macro
from .sidecar import drop_status_label

# Registry files whose entries are recall-gated by alias/name match.
GATED_REGISTRIES = [
    "characters.md", "locations.md", "factions.md", "items.md", "canon-events.md",
]
# The piece files a SCENARIO author edits. events.md is here but not in the
# registries above: unfired event rules must never reach the Writer.
SCENARIO_PIECE_FILES = [
    "characters.md", "locations.md", "items.md", "factions.md",
    "threads.md", "events.md",
]
# All files that hold indexable entries.
# Indexes that are rebuilt from the story (semantic recall, story search) and SQLite's side files: never copied or exported.
DERIVED_DB_PATTERNS = ("*.db", "*.db-wal", "*.db-shm", "*.db-journal")
DERIVED_DB_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal")
INDEX_FILES = [
    "player.md", "characters.md", "locations.md", "factions.md", "items.md",
    "canon-events.md", "threads.md",
]
# Lorebook weight tiers (Wave 2): rank multiplier for activation. `critical`
# (like `pinned:`) is always in context; the rest activate on trigger match and
# compete for the lore budget ranked by weight x importance.
WEIGHTS = {"minor": 0.5, "supplementary": 0.75, "standard": 1.0,
           "important": 1.5, "critical": 2.0}


def _attr_true(v) -> bool:
    return str(v or "").strip().lower() in ("true", "yes", "1", "on")


def _safe_child(root: Path, name: str) -> bool:
    """True iff `root / name` is a DIRECT child of root — blocks a slug like
    '..\\..\\Windows\\Temp' from escaping the library root (arbitrary rmtree)."""
    if not name or name in (".", ".."):
        return False
    try:
        return (root / name).resolve().parent == root.resolve()
    except OSError:
        return False


# A quantified group that itself contains a quantifier — (a+)+, (\w+\s*)+, (.*a){25}.
_NESTED_QUANT = re.compile(r"\([^)]*[+*][^)]*\)[+*{]")
# A quantified group containing an alternation — (a|a)+$, (a|ab)+ — the other
# classic backtracking bomb, which _NESTED_QUANT misses (no inner quantifier).
# Output-scrub rules almost never quantify an alternation, so the false-positive
# cost is acceptable for the gain of closing this ReDoS class.
_QUANT_ALT = re.compile(r"\([^)]*\|[^)]*\)[+*{]")


def safe_output_regex(pattern: str) -> bool:
    """ST-31 guard: reject a user/imported regex likely to catastrophically
    backtrack (ReDoS) — too long, or a quantified group that itself contains a
    quantifier or an alternation: (a+)+, (\\w+\\s*)+, (.*a){25}, (a|a)+. A cheap
    heuristic (not a full ReDoS solver) that blocks the practical bombs while
    passing ordinary patterns (\\bword\\b, colou?r). Critical because rules ride
    inside shared/imported worlds and run while the app-wide generation lock is
    held."""
    if not pattern or len(pattern) > 200:
        return False
    if _NESTED_QUANT.search(pattern) or _QUANT_ALT.search(pattern):
        return False
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


def _safe_zip_member(dst: Path, name: str) -> bool:
    """True iff extracting archive entry `name` stays under `dst`. Blocks `..`
    segments AND absolute/drive/UNC entries (an absolute join silently drops dst,
    so a `C:/...` or `/etc/...` entry would otherwise write anywhere) — Zip-Slip."""
    if not name or name.endswith("/"):
        return False
    p = Path(name)
    if p.is_absolute() or p.drive or p.anchor:
        return False
    try:
        return (dst / name).resolve().is_relative_to(dst.resolve())
    except OSError:
        return False
# Governing rule files: global masters resolved save -> scenario -> global (Phase 5).
RULE_FILES = templates.RULE_FILES
# Map a promotion "kind" to its home file.
KIND_FILE = {
    "character": "characters.md", "location": "locations.md",
    "faction": "factions.md", "item": "items.md",
    "canon-event": "canon-events.md", "thread": "threads.md",
}
# Registries of THINGS that have one name each. A promotion for a title already in one of
# these belongs to the existing entry. Threads and canon events are left out on purpose:
# two events can share a title, and a thread's resolved/open state has its own rules.
ENTITY_FILES = frozenset({"characters.md", "locations.md", "factions.md", "items.md"})
# Most aliases one entry keeps. Measured with a local 4B lore-keeper over 240 turns: aliases
# grew by case variants and run-on repeats ("corwin the mudlark corwin corwin the mudlark corwin")
# into lines of 400+ characters, and every alias is scanned against the story each turn.
MAX_ALIASES = 12
MAX_ALIAS_WORDS = 5
_ALIAS_LEAD = frozenset({"the", "a", "an"})
_ALIAS_FILLER = frozenset({"the", "a", "an", "of", "and", "de", "la", "le"})


def name_key(name) -> str:
    """A name reduced to what makes it the same name: lower case, letters and digits, a
    leading "the" dropped. "The Blackwood Tavern", "blackwood tavern" and "Blackwood-Tavern"
    are one key; "Ottoline Pike" and "Ottoline Wren" are two."""
    words = re.findall(r"[a-z0-9]+", str(name or "").lower())
    if len(words) > 1 and words[0] in _ALIAS_LEAD:
        words = words[1:]
    return " ".join(words)


# Titles that go in front of a person's name without making them someone else (D-083). Family words (father, sister, uncle) and
# "old"/"young" are left out on purpose: "Father Renn" may be Renn's father, "Young Renn" his son.
HONORIFICS = frozenset({
    "mr", "mrs", "ms", "miss", "mister", "mistress", "master", "sir", "dame", "lord", "lady", "dr", "doctor", "prof",
    "professor", "capt", "captain", "sgt", "sergeant", "lt", "lieutenant", "commander", "colonel", "major", "general",
    "constable", "officer", "inspector", "detective", "reverend", "judge", "king", "queen", "prince", "princess", "duke",
    "duchess", "count", "countess", "baron", "baroness"})


def split_honorific(name) -> tuple[str, str]:
    """(the title in front of `name` or "", the rest as a name key). "Captain Renn" -> ("captain", "renn"), "Renn" ->
    ("", "renn"). A name that is only a title keeps it as its name."""
    words = name_key(name).split()
    if len(words) > 1 and words[0] in HONORIFICS:
        return words[0], " ".join(words[1:])
    return "", " ".join(words)


def usable_alias(alias, taken: set[str]) -> bool:
    """Is this a name an entry could answer to, and a new one? Refuses an empty one, a
    repeat (same key), a run-on (more than MAX_ALIAS_WORDS words), and one that says a
    content word twice: that is a model echoing its own list back, not a nickname."""
    key = name_key(alias)
    words = key.split()
    if not key or key in taken or len(words) > MAX_ALIAS_WORDS:
        return False
    content = [w for w in words if len(w) >= 3 and w not in _ALIAS_FILLER]
    return len(content) == len(set(content))


# A character's `relationships:` line ("slug: note; slug: note"). It is the tie record: who this
# character is bound to and how. Bounds mirror the fold's own (summarizer.REL_LIMIT = 800).
MAX_TIES = 16
MAX_TIES_CHARS = 800


def parse_ties(value: str) -> list[tuple[str, str]]:
    """Read a `relationships:` value into (other, note) pairs. A part with no ":" or "=" is a tie with no note."""
    out = []
    for part in str(value or "").split(";"):
        part = part.strip()
        if not part:
            continue
        sep = ":" if ":" in part else ("=" if "=" in part else None)
        if sep:
            a, b = part.split(sep, 1)
            out.append((a.strip(), b.strip()))
        else:
            out.append((part, ""))
    return out


def _undouble(slug: str) -> str:
    """"bram-halloran-bram-halloran" is "bram-halloran". A small model writes a person's slug twice (the fold's known slip,
    D-029); in a measured 120-turn story 8 of the 14 ties it ADDED were such copies of a tie already on the line, under a
    key no entry answers to. Only two equal halves collapse; an odd number of words can never split into two."""
    parts = slug.split("-")
    half = len(parts) // 2
    return "-".join(parts[:half]) if half and parts[:half] == parts[half:] else slug


def merge_ties(old: str, new: str, own: str = "") -> str:
    """The `relationships:` line after a fold, decided by code and not by what the model happened to restate.

    A fold hands the model the current entry and keeps whatever it writes back. Before this, a rewrite that left
    the line out CLEARED it ("a dropped relationship is an intentional clear"), and a small model leaves it out:
    in a measured 120-turn story the tie reached the prompt in 2 of 12 questions about it, and the last save held
    no tie on any of six characters (D-058). So omission is not a clear any more. What the rewrite may do:
      * add a tie to someone not yet on the line, up to MAX_TIES and MAX_TIES_CHARS (a new tie that does not fit
        is left out; one already on the line is never dropped to make room);
      * give a note to a tie that has none;
      * not tie a character to itself.
    What it may NOT do is change a note already on file. The first version let a rewrite replace one, and the next real
    run showed what a small model does with that: "her brother" became "his sister" (the same tie from the other
    person's side), two cousins became "counselor", and a tie nobody planted appeared. First write wins, as for a
    character's looks (plan principle 6); a tie the story really changed is an edit of the file, which stays the truth
    (invariant 7), as is removing one. Ties are keyed by the other character's slug, so "Hollis Wren" and "hollis-wren"
    are one tie."""
    merged: dict[str, tuple[str, str]] = {}
    for a, note in parse_ties(old):
        key = templates.slugify(a)
        if key and key not in merged:
            merged[key] = (a, note)

    def line() -> str:
        return "; ".join(f"{a}: {n}" if n else a for a, n in merged.values())

    for a, note in parse_ties(new):
        key = _undouble(templates.slugify(a))
        if not key or key == own:
            continue
        if key != templates.slugify(a):
            a = key                      # written as the person's own slug, not the doubled one the model sent
        if key in merged:
            if note and not merged[key][1]:
                was = merged[key]
                merged[key] = (was[0], note)
                # A note only ever lengthens the line, so one that would pass the bound is not given (and a line
                # already past it, written by hand, is left exactly as it was).
                if len(line()) > MAX_TIES_CHARS:
                    merged[key] = was
        elif len(merged) < MAX_TIES:
            merged[key] = (a, note)
            if len(line()) > MAX_TIES_CHARS:
                del merged[key]
    return line()


REPLY_LENGTHS = ("short", "medium", "long")      # a story may set its own (state.json), else the app's setting applies

# Files a custom lore type may NEVER shadow: built-in registries, rules, and
# the non-registry story files (declaring "events" as a lore type would turn
# unfired event rules into Writer-visible lorebook entries).
_RESERVED_MD = set(INDEX_FILES) | set(templates.RULE_FILES) | {
    ".md", "events.md", "premise.md", "world-bible.md", "transcript.md",
    "custom-instructions.md",
}
# Files exposed in the GUI Memory editor, in display order.
EDITABLE_FILES = [
    "premise.md", "world-bible.md", "writer-rules.md", "memory-rules.md",
    "rpg-rules.md",
    "player.md", "characters.md", "locations.md", "factions.md", "items.md",
    "canon-events.md", "threads.md", "events.md", "custom-instructions.md",
    "memory/scenes.md", "memory/arc.md", "memory/timeline.md",
    "memory/facts.md", "memory/character-memories.md", "memory/author-changes.md", "memory/companion-chat.md",
    "transcript.md", "state.json",
]

_TURN_RE = re.compile(r"<!--\s*@(player|narrator)\s*-->\s*\n(.*?)(?=\n<!--\s*@|\Z)",
                      re.DOTALL)
# The anchor accepts anything slugify() can PRODUCE, which since it became
# unicode-aware is no longer just [a-z0-9-]. When the two disagreed the
# anchor stopped matching and the whole `{#slug}` fell into the TITLE group:
# the entry re-parsed under a doubled slug, merge_entry never found it again
# so every later fold appended a duplicate, and its triggers became the
# mangled title, so it could never activate. Excluding braces and whitespace
# is the real constraint — slugify emits neither.
_HEADING_RE = re.compile(r"^##\s+(.*?)\s*(?:\{#([^\s{}]+)\})?\s*$")
# An attribute header line = a lowercase single-token key, so prose such as
# "She said: hello" is never mistaken for an attribute (bug: body-text loss).
_ATTR_RE = re.compile(r"^([a-z][a-z0-9_-]{0,20}):\s?(.*)$")
# Same widening, same reason: [[меч]] matched nothing, so references,
# dangling-ref checks and the "Referenced (by name)" section were all inert
# for a non-Latin world. The type prefix still ends at the colon, and a slug
# can never contain one (slugify turns it into a dash).
_LINK_RE = re.compile(r"\[\[(?:[a-z-]+:)?([^\s\[\]:]+)\]\]")
_ZW = "​"  # zero-width space used to neutralize turn delimiters in stored text
# A timeline line's source-turn tag, e.g. "[T6-10]" -> (6, 10).
_SNAP_NAME_RE = re.compile(r"\d{8}-\d{6}(?:-\d+)?")
_TL_RANGE_RE = re.compile(r"\[T(\d+)-(\d+)\]")
# An explicit range in a recall reference: "T6-10", "6 - 10", "6 to 10".
_REF_RANGE_RE = re.compile(r"T?(\d+)\s*(?:-|–|to)\s*T?(\d+)", re.IGNORECASE)


def _turns_block(turns: list[dict]) -> str:
    """Render turns verbatim, labeled by speaker (for recall output)."""
    out = []
    for t in turns:
        who = "PLAYER" if t["role"] == "player" else "NARRATOR"
        out.append(f"[{who}] {t['text']}")
    return "\n\n".join(out)


def _range_from_ref(ref: str, timeline_text: str,
                    scenes: list["Entry"]) -> tuple[int, int] | None:
    """Resolve a recall reference to a 1-based inclusive turn range, trying in order:
    an explicit range, a timeline line matching the reference text, then a scene
    slug's `turns:` attr. Returns None if nothing resolves."""
    # An explicit range only when the WHOLE reference is one. `search` matched any
    # incidental pair of numbers, and it ran first: quoting a timeline line back —
    # the natural thing for the model to do — turned "the siege lasted 2-3 days"
    # into turns 2-3 and handed the story's opening to the writer as the siege,
    # labelled verbatim. Text now goes to the timeline/scene lookups first.
    m = _REF_RANGE_RE.fullmatch(ref.strip())
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    needle = ref.lower().strip()
    slug = templates.slugify(ref)
    for line in timeline_text.splitlines():
        if needle and needle in line.lower():
            rm = _TL_RANGE_RE.search(line)
            if rm:
                return (int(rm.group(1)), int(rm.group(2)))
    for e in scenes:
        if e.slug == slug or (needle and needle in (e.title + " " + e.body).lower()):
            tm = re.match(r"\s*(\d+)-(\d+)", e.attrs.get("turns", ""))
            if tm:
                return (int(tm.group(1)), int(tm.group(2)))
    # Nothing named it. Only now fall back to a range embedded in the text.
    m = _REF_RANGE_RE.search(ref)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        return (min(a, b), max(a, b))
    return None


def _unhide(text: str) -> str:
    """Undo Entry.render's '<!--' neutralization, so the round-trip is exact.
    The transcript pair (_render_turn / turns()) does the same thing."""
    return text.replace("<" + _ZW + "!--", "<!--")


def _strip_comments(text: str) -> str:
    """Blank out HTML-comment regions, preserving newlines so line indices stay
    aligned. An unterminated '<!--' hides to end of text. Used by BOTH parse_entries
    and heading location so the two can never disagree (bug: duplicate entries)."""
    out = []
    i, n, in_c = 0, len(text), False
    while i < n:
        if not in_c:
            if text.startswith("<!--", i):
                in_c, i = True, i + 4
            else:
                out.append(text[i])
                i += 1
        else:
            if text.startswith("-->", i):
                in_c, i = False, i + 3
            else:
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
    return "".join(out)


def _fallback_slug(slug, title) -> str:
    """The slug an entry gets when it has none of its own.

    ONE definition, used by Entry (which parse_entries builds) and by
    _real_headings (which the textual upsert/remove index uses). When only Entry
    had it the two disagreed: the parser saw `e-2d86c2a6` and the upsert index
    saw "", so `upsert_entry` appended a second copy of the section instead of
    replacing it, and `set_hidden` reported a successful reveal that changed
    nothing the reader sees. A digest of the title is stable across runs and
    keeps two differently-named entries apart."""
    s = str(slug or "").strip()
    if s:
        return s
    digest = hashlib.sha1(str(title or "").encode("utf-8")).hexdigest()[:8]
    return f"e-{digest}"


@dataclass
class Entry:
    title: str
    slug: str
    aliases: list[str] = field(default_factory=list)
    importance: int = 3
    attrs: dict[str, str] = field(default_factory=dict)
    body: str = ""

    def __post_init__(self) -> None:
        # An entry MUST have a slug. render() writes `{#}` without one, which
        # parse_entries cannot read back as an anchor, so the entry re-parses
        # under a mangled slug and every later lookup misses it. Worse, two
        # entities whose names both slug to nothing ("???" and "!!!") shared the
        # empty key and _replace_or_append overwrote one with the other.
        # Several producers guard this (pieces._entry_from_dict 400s,
        # generator._entry_from returns None) and several do not — the card
        # importer and the character library among them. A digest of the title
        # is stable across runs and keeps distinct names distinct.
        self.slug = _fallback_slug(self.slug, self.title)
        # The title and every attr VALUE must be one line, because render()
        # writes them as `## {title}  {#slug}` and `key: value` and
        # parse_entries stops at the first line that is not an attr. A newline
        # anywhere in here silently swallows every attribute after it — a
        # generated character kept `status` and lost skills, stats,
        # relationships, wants and motivation; an imported card lost the whole
        # `triggers:` line, so the lorebook keys it shipped never fired.
        # summarizer._one_line and planner._write_chapter each guard their own
        # writer and explain why; generator.py, srv/transfer.py and rpg.apply
        # did not. One guard where every producer meets, rather than five.
        self.title = " ".join(str(self.title or "").split())
        self.aliases = [" ".join(str(a).split()) for a in self.aliases
                        if str(a).strip()]
        self.attrs = {k: " ".join(str(v).split()) for k, v in self.attrs.items()}
        # Clamped here too: `importance` is multiplied into the activation score
        # and +100 is the sentinel for pinned/critical/current-location, so a
        # hand-edited or imported `importance: 100` scored as always-on, skipped
        # the lore-budget cutoff, and starved every other entry out of the
        # prompt. Every producer that could clamp does; the PARSER did not.
        try:
            self.importance = max(1, min(5, int(self.importance)))
        except (TypeError, ValueError):
            self.importance = 3

    def triggers(self) -> list[str]:
        """Activation keywords: title + slug + aliases + the optional `triggers:`
        attr (extra lorebook keywords beyond names, Wave 2)."""
        extra = [t.strip() for t in self.attrs.get("triggers", "").split(",")
                 if t.strip()]
        return [x for x in ([self.title, self.slug] + self.aliases + extra) if x]

    # --- lorebook attributes (Wave 2; all optional, absent = old behavior) ---
    def weight(self) -> str:
        w = self.attrs.get("weight", "").strip().lower()
        return w if w in WEIGHTS else "standard"

    def weight_factor(self) -> float:
        return WEIGHTS[self.weight()]

    def pinned(self) -> bool:
        return _attr_true(self.attrs.get("pinned"))

    def hidden(self) -> bool:
        return _attr_true(self.attrs.get("hidden"))

    def links(self) -> list[str]:
        """Slugs of explicitly linked pieces (`links: slug, slug`)."""
        return [templates.slugify(p) for p in self.attrs.get("links", "").split(",")
                if p.strip()]

    # --- Tier 2 lorebook activation refinements (all optional) ---
    def _csv(self, key: str) -> list[str]:
        return [t.strip() for t in self.attrs.get(key, "").split(",") if t.strip()]

    def triggers_all(self) -> list[str]:
        """ST-13: extra keys that must ALL be present too (AND). Empty = no gate."""
        return self._csv("triggers_all")

    def triggers_not(self) -> list[str]:
        """ST-13: keys that SUPPRESS the entry if any is present (NOT)."""
        return self._csv("triggers_not")

    def chance(self) -> int | None:
        """ST-11: activation probability 0-100, or None if unset/unparseable.
        `isascii` guard: Python int() accepts Unicode digits (e.g. '٣'), which a
        human never meant as a percentage — treat those as unset, not 3."""
        raw = self.attrs.get("chance", "").strip().rstrip("%")
        if not raw or not raw.isascii():
            return None
        try:
            return max(0, min(100, int(raw)))
        except ValueError:
            return None

    def group(self) -> str:
        """ST-12: inclusion-group name; only one activated member of a group is
        kept (weighted). Empty = ungrouped (always kept if activated)."""
        return self.attrs.get("group", "").strip()

    def _int_attr(self, key: str) -> int | None:
        raw = self.attrs.get(key, "").strip()
        if not raw or not raw.isascii():   # ignore Unicode-digit junk, not "3"
            return None
        try:
            return max(0, int(raw))
        except ValueError:
            return None

    def delay(self) -> int | None:
        """ST-10: entry stays dormant until at least N messages have happened."""
        return self._int_attr("delay")

    def sticky(self) -> int | None:
        """ST-10: once triggered, stays active for the next N messages even after
        it leaves the immediate context window."""
        return self._int_attr("sticky")

    def cooldown(self) -> int | None:
        """ST-10: after firing, stays quiet for N messages unless re-mentioned."""
        return self._int_attr("cooldown")

    def semantic(self) -> bool:
        """ST-17: activate by embedding similarity (the retriever) rather than
        keywords. Author with `semantic: true` (or `trigger: semantic`)."""
        return (_attr_true(self.attrs.get("semantic"))
                or self.attrs.get("trigger", "").strip().lower() == "semantic")

    def recurse(self) -> bool:
        """ST-14: this entry's body may trigger further entries (one extra pass,
        depth-capped). Opt-in with `recurse: true`."""
        return _attr_true(self.attrs.get("recurse"))

    def render(self) -> str:
        # One line each, HERE and not only in __post_init__. The constructor
        # cannot see an attrs dict that is filled in afterwards, and
        # generator._character_entry does exactly that — so the guard added for
        # that producer was bypassed by that producer: a generated character
        # kept `wants` up to its newline and lost `motivation` entirely, the
        # remainder becoming body prose. This is the only place attrs become
        # `key: value` lines, so it is the one place the rule cannot be dodged.
        # Neutralize '<!--' in everything model- or user-supplied, EXACTLY as
        # _render_turn does for the transcript, and reversed in parse_entries.
        # parse_entries runs _strip_comments first, and an UNTERMINATED '<!--'
        # hides to end of text — so a single one of those in a body or an attr
        # deleted every entry written after it in that file: gone from
        # entries(), from the index, and from the prompt, including a `pinned:`
        # one (invariants 4 and 7). A model can emit it in ordinary prose.
        safe = lambda v: str(v).replace("<!--", "<" + _ZW + "!--")   # noqa: E731
        one = lambda v: safe(" ".join(str(v).split()))     # noqa: E731
        lines = [f"## {one(self.title)}  {{#{self.slug}}}"]
        if self.aliases:
            lines.append("aliases: " + ", ".join(
                one(a).replace(",", " ") for a in self.aliases if one(a)))
        lines.append(f"importance: {self.importance}")
        for k, v in self.attrs.items():
            if v:
                lines.append(f"{k}: {one(v)}")
        # A '## ' line inside a body would re-parse as a NEW entry and truncate
        # this one (registry sections are ## headings) — demote to '###' so
        # user markdown sub-headers survive the save/parse round-trip.
        #
        # Split on splitlines(), not on a `(?m)^` regex. Python's `^` matches
        # only at the start and after '\n', while parse_entries and
        # _real_headings both use str.splitlines(), which ALSO breaks on \v \f
        # \x1c \x1d \x1e \r, NEL, U+2028 and U+2029. A body carrying any of
        # those before '## ' therefore slipped past this demotion and forged a
        # second entry — with any slug and any attrs it chose.
        body = "\n".join(
            ("###" + ln[2:]) if re.match(r"##(?=\s)", ln) else ln
            for ln in safe(self.body.strip()).splitlines())
        return "\n".join(lines) + "\n\n" + body + "\n"

    def oneline(self) -> str:
        status = self.attrs.get("status", "")
        first = self.body.strip().splitlines()[0] if self.body.strip() else ""
        return f"{self.title} — {status or first}".strip(" —")

    def relationships(self) -> list[tuple[str, str]]:
        """Parse the optional `relationships:` attr ("slug: note; slug: note")."""
        return parse_ties(self.attrs.get("relationships", ""))

    def holder(self) -> str:
        """Who holds this piece, from the optional `holder:` attr (a slug or a name), as a slug. Only an item has one in
        practice. The author states it; a fold never writes it, so it is not lost to a rewrite."""
        return templates.slugify(self.attrs.get("holder", ""))

    def stats(self) -> dict[str, int]:
        """Parse the optional `stats:` attr ("strength 3, agility 1" — `name value`
        or `name: value`, comma-separated). Markdown is the authoritative BASELINE
        for attributes; the mutable pools (hp/xp/...) stay in state.json."""
        out: dict[str, int] = {}
        for part in self.attrs.get("stats", "").split(","):
            part = part.strip().rstrip(".")
            if not part:
                continue
            m = re.match(r"^([a-z][a-z_-]*)\s*:?\s*([+-]?\d+)$", part.lower())
            if m:
                out[m.group(1)] = int(m.group(2))
        return out

    def skills(self) -> list[tuple[str, str | None]]:
        """Parse the optional `skills:` attr ("name (stat), name (stat), name").
        Returns (skill_name, governing_stat|None). Feeds the RPG module's tiered
        skill bonus (see rpg.skill_mod); purely descriptive when RPG is off."""
        return self._name_stat_list("skills")

    def abilities(self) -> list[tuple[str, str | None]]:
        """Parse the optional `abilities:` attr (Wave 3 level-up grants) — same
        `name (stat)` shape as skills; an ability counts as a trained skill."""
        return self._name_stat_list("abilities")

    def titles(self) -> list[str]:
        return [t.strip() for t in self.attrs.get("titles", "").split(",")
                if t.strip()]

    def _name_stat_list(self, key: str) -> list[tuple[str, str | None]]:
        out: list[tuple[str, str | None]] = []
        for part in self.attrs.get(key, "").split(","):
            part = part.strip()
            if not part:
                continue
            m = re.match(r"^(.*?)\s*\(([^)]*)\)\s*$", part)
            if m:
                out.append((m.group(1).strip(), m.group(2).strip().lower() or None))
            else:
                out.append((part, None))
        return out


def parse_entries(text: str) -> list[Entry]:
    """Parse '## Name {#slug}' sections with key: value headers + body.
    HTML comments (skeleton examples) are ignored."""
    text = _strip_comments(text)
    entries: list[Entry] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = _HEADING_RE.match(lines[i])
        if not m:
            i += 1
            continue
        title = _unhide(m.group(1).strip())
        slug = m.group(2) or templates.slugify(title)
        aliases: list[str] = []
        importance = 3
        attrs: dict[str, str] = {}
        i += 1
        # header block: only lowercase-token key:value lines, until the first line
        # that isn't one (blank line or start of body).
        while i < len(lines) and lines[i].strip():
            am = _ATTR_RE.match(lines[i])
            if not am:
                break
            key, val = am.group(1), _unhide(am.group(2).strip())
            if key == "aliases":
                aliases = [a.strip() for a in val.split(",") if a.strip()]
            elif key == "importance":
                try:
                    importance = int(val)
                except ValueError:
                    pass
            else:
                attrs[key] = val
            i += 1
        body_lines: list[str] = []
        while i < len(lines) and not _HEADING_RE.match(lines[i]):
            body_lines.append(lines[i])
            i += 1
        entries.append(Entry(title, slug, aliases, importance, attrs,
                             _unhide("\n".join(body_lines).strip())))
    return entries


def _real_headings(text: str) -> list[tuple[int, str]]:
    """Heading positions (line index, slug), ignoring headings inside HTML
    comments. Uses the same comment stripping as parse_entries so the two agree."""
    heads = []
    for idx, line in enumerate(_strip_comments(text).splitlines()):
        m = _HEADING_RE.match(line)
        if m:
            title = m.group(1).strip()
            heads.append((idx, _fallback_slug(
                m.group(2) or templates.slugify(title), title)))
    return heads


def _replace_or_append(text: str, entry: Entry) -> str:
    """Textually upsert an entry by slug, preserving everything else. Replaces the
    first matching section AND deletes any duplicate sections of the same slug, and
    keeps a blank line before the following heading so entries can't weld together."""
    lines = text.splitlines()
    heads = _real_headings(text)
    matches = [j for j, (_, slug) in enumerate(heads) if slug == entry.slug]
    if not matches:
        return text.rstrip("\n") + "\n\n" + entry.render().rstrip("\n") + "\n"
    covered: set[int] = set()
    for j in matches:
        start = heads[j][0]
        end = heads[j + 1][0] if j + 1 < len(heads) else len(lines)
        covered.update(range(start, end))
    first_start = heads[matches[0]][0]
    rendered = entry.render().rstrip("\n").splitlines() + [""]  # trailing blank line
    out: list[str] = []
    for idx, line in enumerate(lines):
        if idx == first_start:
            out.extend(rendered)
        if idx in covered:
            continue
        out.append(line)
    return "\n".join(out).rstrip("\n") + "\n"


def _remove_section(text: str, slug: str) -> tuple[str, bool]:
    """Delete every '## ... {#slug}' section by slug. Returns (new_text, removed?)."""
    lines = text.splitlines()
    heads = _real_headings(text)
    matches = [j for j, (_, s) in enumerate(heads) if s == slug]
    if not matches:
        return text, False
    covered: set[int] = set()
    for j in matches:
        start = heads[j][0]
        end = heads[j + 1][0] if j + 1 < len(heads) else len(lines)
        covered.update(range(start, end))
    kept = [ln for idx, ln in enumerate(lines) if idx not in covered]
    return "\n".join(kept).rstrip("\n") + "\n", True


def _world_defaults(data: dict) -> dict:
    """Fill the Wave-1 state.json shape on read (SPEC-V2 A.4) so pre-W1 saves
    migrate lazily on first open: time gains weather; player (location/gold),
    quests and flags appear. Existing values are never touched."""
    tm = data.get("time")
    if not isinstance(tm, dict):
        tm = data["time"] = {"day": 1, "phase": "", "note": ""}
    tm.setdefault("weather", "")
    player = data.get("player")
    if not isinstance(player, dict):
        player = data["player"] = {}
    player.setdefault("location", "")
    player.setdefault("gold", 0)
    if not isinstance(data.get("quests"), dict):
        data["quests"] = {}
    if not isinstance(data.get("flags"), dict):
        data["flags"] = {}
    return data


# --- the cache layout (D-072) ---------------------------------------------------------------------------------------------------
# A provider's prompt cache, and a local server's KV cache, reuse the longest EXACT prefix of the previous request. So the prompt is laid
# out from what never changes to what changes every turn: the writer rules, the other static blocks (RPG rules, style directives, the
# world-update format), and the story and memory sections that change only when an author edits or a fold lands, in one system message;
# then the recent history, which only grows between cuts (`Engine.history_window`); then ONE system message with everything this turn
# brings in (the clock and location, anything built from a clock or random macro, the people, places and things the action activates,
# the live character sheet); then the player's action.
CONTEXT_MARK = "\n\n# STORY & MEMORY CONTEXT\n\n"
SCENE_STATE_HEAD = "# CURRENT SCENE STATE (this turn)\n\n"


def context_with_scene(messages: list[dict]) -> str:
    """The system message and the per-turn scene state as ONE text: everything memory put in the prompt. The side calls (the continuity
    check, the lore-keeper, fate) read the story context as a single block, and the soak's probes ask what memory showed the Writer; in the
    cache layout the clock, the location, the activated entries and the live character sheet sit in their own message before the action
    (D-072), so they are put back after the context here. Anything else (a legacy prompt, a hand-built one) is unchanged."""
    if not messages:
        return ""
    text = str(messages[0].get("content") or "")
    for m in messages[1:]:
        c = str(m.get("content") or "")
        if m.get("role") == "system" and c.startswith(SCENE_STATE_HEAD):
            text += "\n\n" + c[len(SCENE_STATE_HEAD):]
    return text


def echo_line_sets(messages: list[dict]) -> tuple[set[str], set[str]]:
    """The two line sets the echo filter matches a reply against: memory's context (the system message and, in the cache layout, the
    scene state), where a line that reads like a sentence is left alone, and the directives the engine appends (the card, the ties line,
    the chapter goal), dropped even when they read like prose. The scene state is context, not a directive: it carries lore sentences a
    narration may honestly repeat (D-072)."""
    from .streaming import prompt_line_set, system_line_set
    directives = [m for m in messages[1:] if not str(m.get("content") or "").startswith(SCENE_STATE_HEAD)]
    return prompt_line_set(context_with_scene(messages)), system_line_set([*messages[:1], *directives])


def insert_static(content: str, block: str) -> str:
    """Put a static block in the cacheable top of a system message: just before the story-and-memory context, after the static blocks
    already there. A system message with no context (a hand-built one) just gets the block at its end, as it always did."""
    block = block.strip("\n")
    i = content.find(CONTEXT_MARK)
    if i == -1:
        return content + "\n\n" + block
    return content[:i] + "\n\n" + block + content[i:]


# Titles of the sections `_gather_sections` and its sisters make, by how often they change.
_STATIC_TITLES = frozenset({"Premise", "World", "You"})
AUTHOR_CHANGES_TITLE = "Changed by the author (true now; anything earlier that disagrees is out of date)"   # D-089
_SLOW_TITLES = frozenset({"Open threads", "Story so far (arc)", "Established facts (timeless truths)", "Story structure (chapter plan)",
                          "Recent scenes", "Timeline (shorthand; recall a [T..] range for detail)", "Known canon events",
                          AUTHOR_CHANGES_TITLE})
EARLIER_TITLE = "From earlier in the story (the words as they were written)"
_PER_TURN_TITLES = ("Linked to what is in play", "Related past scenes", "Referenced (by name)", "Recalled (semantically related)",
                    "Companion side-chat", "Story beat", "From earlier in the story")


def _stability_rank(title: str, priority: int) -> int:
    """0: written by the author and rarely edited. 1: changes when a fold or an edit lands (the arc, the scenes, the timeline, the
    always-on lore). 2: changes with what the player just said or with the pacing (activated lore, references, recalled scenes); these
    leave the system message for the per-turn message below the history."""
    if title in _STATIC_TITLES:
        return 0
    if title.startswith(_PER_TURN_TITLES):
        return 2
    if title in _SLOW_TITLES:
        return 1
    return 1 if priority == 0 else 2                # lore: always-on entries are slow, activated ones follow the action


@dataclass
class _Assembly:
    """Working state threaded through the four stages of assemble().

    Not an API — a parameter object. assemble() used to be one 300-line function
    where every stage could see every local; this makes the handoffs explicit
    (stage 2 needs `player` and `current_loc_slug` from stage 1, stage 3 needs
    `matched_slugs` from stage 2, stage 4 needs `clock` and `seed`) without
    passing eight arguments down a chain.
    """
    history: list[dict]
    player_input: str
    scenes_tail: int
    budget_tokens: int
    retriever: object = None
    idx: object = None
    # (priority, title, body); priority 0 = always keep. Every stage appends.
    sections: list[tuple[int, str, str]] = field(default_factory=list)
    haystack: str = ""              # everything just said, lowercased
    writer_rules: str = ""
    player: list = field(default_factory=list)
    clock: str = ""
    current_loc_slug: str | None = None
    open_threads: list = field(default_factory=list)
    arc: str = ""
    scenes: str = ""
    turn_index: int = 0
    seed: int = 0
    matched_slugs: set = field(default_factory=set)
    linked_wanted: list = field(default_factory=list)
    ref_slugs: list = field(default_factory=list)
    follow_links: bool = False      # follow holders and ties from what activated (settings: memory.follow_links)
    followed: set = field(default_factory=set)   # slugs the follow pass rendered, so later stages do not repeat them
    web: list | None = None                      # the lore web's edges this turn (D-074), built when first needed
    memories: bool = True           # what the characters in play remember (D-087; settings: memory.character_memories)
    voices: bool = False            # lines the characters in play said before (D-090; settings: memory.voice_lines)
    layout: str = "legacy"          # "cache" orders the sections by stability and sets the per-turn ones aside in `volatile` (D-072)
    volatile: str = ""              # the per-turn sections (the clock and location, clock or random macros), expanded; "" in the legacy layout


class MemoryStore:
    """A single playthrough (save). Reads are layered for the governing rule files
    (writer/memory/rpg): save override -> scenario override -> global instructions.
    Everything else is save-local. Writes to a rule file target its effective layer
    (global by default) so editing a rule updates all saves; make_override() forks a
    save-local copy. All play state (transcript, registries, memory tiers, state.json)
    is written to the save folder."""

    def __init__(self, story_dir: str | Path,
                 instructions_dir: str | Path | None = None,
                 scenario_dir: str | Path | None = None):
        self.dir = Path(story_dir)
        self.instructions_dir = Path(instructions_dir) if instructions_dir else None
        self.scenario_dir = Path(scenario_dir) if scenario_dir else None

    # --- generic file access ---
    def path(self, rel: str) -> Path:
        """The save-local path (used for play-state writes and existence checks)."""
        return self.dir / rel

    def _layer_dirs(self, rel: str) -> list[tuple[str, Path]]:
        """Search order for a file, most specific first."""
        dirs = [("save", self.dir)]
        if rel in RULE_FILES:
            if self.scenario_dir is not None:
                dirs.append(("scenario", self.scenario_dir))
            if self.instructions_dir is not None:
                dirs.append(("global", self.instructions_dir))
        return dirs

    def resolve_read_path(self, rel: str) -> Path:
        for _, d in self._layer_dirs(rel):
            if (d / rel).exists():
                return d / rel
        return self.dir / rel

    def resolve_write_path(self, rel: str) -> Path:
        """Where an edit lands. Non-rule files: the save. Rule files: the layer they
        currently resolve from (existing override wins; else the global master)."""
        if rel in RULE_FILES:
            for _, d in self._layer_dirs(rel):
                if (d / rel).exists():
                    return d / rel
            if self.instructions_dir is not None:
                return self.instructions_dir / rel
        return self.dir / rel

    def layer_of(self, rel: str) -> str:
        for name, d in self._layer_dirs(rel):
            if (d / rel).exists():
                return name
        # Nothing exists yet: report the layer a write would actually target, so the
        # UI label can't disagree with resolve_write_path (only "global" when there
        # really is a global masters dir to write to).
        if rel in RULE_FILES and self.instructions_dir is not None:
            return "global"
        return "save"

    def read(self, rel: str) -> str:
        p = self.resolve_read_path(rel)
        if not p.exists():
            return ""
        # On Windows a read that lands just as write() swaps the file in is refused with a sharing violation (WinError 5 or
        # 32): a page loading during an autosave got an error instead of the world. Retry briefly, as write() does.
        for attempt in range(10):
            try:
                return p.read_text(encoding="utf-8")
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.02)

    def write(self, rel: str, text: str) -> None:
        """Atomic write (temp then os.replace) to the file's effective layer.
        The temp name is per-write unique so two concurrent writers to the same
        file can't clobber each other's in-progress `.tmp` (they still serialize
        at the final os.replace, which is atomic)."""
        p = self.resolve_write_path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            # os.replace is atomic, but on Windows it raises a sharing violation
            # (WinError 5) if an AV scanner/indexer — or a concurrent writer —
            # has the target momentarily open. Retry briefly before giving up.
            for attempt in range(10):
                try:
                    os.replace(tmp, p)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.02)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def make_override(self, rel: str) -> bool:
        """Fork a save-local copy of an inherited rule file so edits affect only this
        save. Returns False if not a rule file or an override already exists.

        Never forks emptiness: if nothing resolves (a partial install, a synced
        tree, a deleted master) `read` returns "", and writing that would create a
        0-byte file that permanently shadows the master — the rules would be
        silently gone for this save even after the master came back. Fall back to
        the shipped default instead."""
        if rel not in RULE_FILES or (self.dir / rel).exists():
            return False
        body = self.read(rel)
        if not body.strip():
            body = templates.default_rule(rel)
        if not body.strip():
            return False
        (self.dir / rel).write_text(body, encoding="utf-8")
        return True

    def remove_override(self, rel: str) -> bool:
        """Drop a save-local rule override, reverting to the inherited version."""
        p = self.dir / rel
        if rel in RULE_FILES and p.exists():
            p.unlink()
            return True
        return False

    def reset_rule(self, rel: str) -> bool:
        """Restore a rule file to its current shipped default, at its effective layer
        (an existing save/scenario override is reset in place; otherwise the global
        master). The escape hatch for a rule that drifted stale. Non-rule -> False."""
        if rel not in RULE_FILES:
            return False
        self.write(rel, templates.default_rule(rel))
        return True

    @property
    def title(self) -> str:
        try:
            data = json.loads(self.read("meta.json"))
        except json.JSONDecodeError:
            return self.dir.name
        return data.get("title", self.dir.name) if isinstance(data, dict) \
            else self.dir.name

    # --- custom lore types (Wave 2) ---------------------------------------
    def custom_files(self) -> list[str]:
        """Extra typed registry files this save (meta.json) and/or its scenario
        (scenario.json) declare — e.g. races.md, rules.md. Names are sanitized:
        bare .md filenames only, never paths, never a built-in file."""
        names: list[str] = []
        # Types this save has deleted. Without them a scenario-declared type
        # came back on every open, because the scenario's list is read live.
        try:
            removed = set(json.loads(
                (self.dir / "meta.json").read_text(encoding="utf-8")
            ).get("removed_files") or [])
        except (json.JSONDecodeError, OSError, AttributeError):
            removed = set()
        for path in (self.dir / "meta.json",
                     (self.scenario_dir / "scenario.json")
                     if self.scenario_dir else None):
            if path is None or not path.exists():
                continue
            try:
                declared = json.loads(path.read_text(encoding="utf-8")) \
                    .get("custom_files", [])
            except (json.JSONDecodeError, AttributeError):
                continue
            for raw in declared if isinstance(declared, list) else []:
                base = str(raw).removesuffix(".md")
                if not re.search(r"[A-Za-z0-9]", base):
                    continue                      # slugify would invent a name
                name = templates.slugify(base) + ".md"
                if name not in names and name not in _RESERVED_MD \
                        and name not in removed:
                    names.append(name)
        return names

    def gated_registries(self) -> list[str]:
        return GATED_REGISTRIES + self.custom_files()

    def index_files(self) -> list[str]:
        return INDEX_FILES + self.custom_files()

    def add_custom_file(self, name: str, description: str = "") -> str:
        """Declare (and seed) a new typed lore file on this save. Returns the
        sanitized filename."""
        base = str(name).removesuffix(".md")
        if not re.search(r"[A-Za-z0-9]", base):
            raise ValueError(f"not a usable lore file name: {name!r}")
        name = templates.slugify(base) + ".md"
        if name in _RESERVED_MD:
            raise ValueError(f"not a usable lore file name: {name!r}")
        try:
            meta = json.loads(self.read("meta.json"))
        except json.JSONDecodeError:
            meta = {}
        declared = meta.setdefault("custom_files", [])
        # Re-adding clears the delete tombstone, or custom_files() would keep
        # filtering the type back out and it could never be restored.
        tomb = [f for f in (meta.get("removed_files") or []) if f != name]
        changed = tomb != (meta.get("removed_files") or [])
        if changed:
            meta["removed_files"] = tomb
        if name not in declared:
            declared.append(name)
            changed = True
        if changed:
            self.write("meta.json", json.dumps(meta, indent=2))
        if not self.path(name).exists():
            label = name.removesuffix(".md").replace("-", " ").title()
            self.write(name, f"# {label}\n\n"
                             f"{description or f'{label} — custom lore registry.'}\n")
        return name

    # --- timeless facts (Wave 2 semantic memory) ---------------------------
    def facts(self) -> list[str]:
        return [ln[2:].strip() for ln in self.read("memory/facts.md").splitlines()
                if ln.startswith("- ")]

    def add_facts(self, new: list[str]) -> int:
        """Append timeless world facts as bullets, deduped case-insensitively.
        Returns how many were actually added.

        Bounded on both axes because facts.md is the most permanent thing a fold
        can write: every fact rides EVERY later prompt, and nothing ever prunes
        the file. One fold emitting a wall of text, or a hundred "facts", would
        be paid for on every turn from then on. 240 chars is well past any real
        one-line world truth ("The capital is Asterhold"), and 24 per fold is
        more than the instruction ever asks for."""
        have = {f.lower() for f in self.facts()}
        added: list[str] = []
        if len(new) > 24:
            # Loudly. Every other bound in this pipeline either produces a
            # `validator: dropped ...` line the player sees or a health entry;
            # this one silently discarded the tail, and a fold is one-way, so
            # those facts had no second chance to be established.
            self.log_degraded("fold", f"{len(new) - 24} fact(s) beyond the "
                                      "per-fold limit of 24 were not recorded")
        for f in new[:24]:
            # Collapse whitespace INCLUDING newlines — an embedded "\n- " would
            # write extra bullets and break the dedupe round-trip.
            t = " ".join(str(f).split())[:240] if f else ""
            if t and t.lower() not in have:
                have.add(t.lower())      # also dedupes within the batch itself
                added.append(t)
        if added:
            text = self.read("memory/facts.md").rstrip("\n")
            self.write("memory/facts.md",
                       text + "\n" + "\n".join(f"- {f}" for f in added) + "\n")
        return len(added)

    # --- story mode + beats (Wave 3) ---------------------------------------
    def mode(self) -> str:
        """Save-level story mode: 'simple' (tap-and-play, no mechanics, Logic
        Agent skipped) or 'rpg' (full campaign). Falls back to the RPG toggle
        for saves that predate the mode field."""
        try:
            m = json.loads(self.read("meta.json")).get("mode", "")
        except json.JSONDecodeError:
            m = ""
        if m in ("simple", "rpg"):
            return m
        return "rpg" if self.rpg_enabled() else "simple"

    def beats(self) -> list[str]:
        """The optional Acts/Arcs/Beats pacing list: '- ' bullets under a
        '## Beats' heading in memory/arc.md. The Logic Agent is steered by the
        current one and advances via the beat_advance delta."""
        out: list[str] = []
        in_beats = False
        for ln in self.read("memory/arc.md").splitlines():
            if ln.strip().lower().startswith("## beats"):
                in_beats = True
            elif ln.startswith("## "):
                in_beats = False
            elif in_beats and ln.strip().startswith("- "):
                out.append(ln.strip()[2:].strip())
        return out

    def outline_block(self) -> str:
        """Compact steering line for the current chapter (the rolling book plan in
        memory/outline.md). Injected into context like beats — the ONLY per-turn
        cost of the chapter planner. Empty when there's no outline. Kept here (not
        in planner) so assemble can read it without the LLM-bearing planner."""
        chapters = self.entries("memory/outline.md")
        if not chapters:
            return ""

        def status(c):
            return (c.attrs.get("status", "planned") or "planned").strip().lower()

        active = next((c for c in chapters if status(c) == "active"), None) \
            or next((c for c in chapters if status(c) != "done"), None)
        if active is None:
            return ""
        idx = chapters.index(active)
        done = sum(1 for c in chapters if status(c) == "done")
        upcoming = [c.title for c in chapters[idx + 1:idx + 3]]
        # Numbered by POSITION. `done + 1` agrees only while every done
        # chapter precedes the active one, and outline.md is documented as
        # hand-editable and read here without a reconcile.
        lines = [f"You are in Chapter {idx + 1}: {active.title}."]
        if active.body.strip():
            lines.append("Chapter goal — steer the story toward this; do not rush "
                         f"or skip past it: {active.body.strip()}")
        if upcoming:
            lines.append("Later chapters (do NOT jump ahead to these): "
                         + "; ".join(upcoming))
        return "\n".join(lines)

    # --- companion side-chat log (Wave 3; NOT the transcript) ---------------
    def append_companion_chat(self, slug: str, user_text: str,
                              reply: str) -> None:
        """Log one side-chat exchange to memory/companion-chat.md — out-of-band
        by design: no turn counter, no folds, no timeline impact."""
        text = self.read("memory/companion-chat.md").rstrip("\n")
        block = (f"\n\n**You → {slug}:** {user_text.strip()}\n"
                 f"**{slug}:** {reply.strip()}")
        self.write("memory/companion-chat.md", text + block + "\n")

    def companion_chat_tail(self, slug: str = "", lines: int = 10) -> str:
        """The recent side-chat lines (optionally one companion's) — the short
        digest the Memory Manager gets so the story can react to private talk."""
        out = [ln for ln in self.read("memory/companion-chat.md").splitlines()
               if ln.startswith("**")
               and (not slug or f"{slug}:**" in ln or f"→ {slug}:" in ln)]
        return "\n".join(out[-lines:])

    # --- scenario event rules + opening override (Wave 4) -------------------
    def event_rules(self, include_consumed: bool = False) -> list[Entry]:
        """Authored "when X, then Y" rules from events.md — Logic Agent input,
        never the Writer's (unfired events must not leak into prose)."""
        out = []
        for e in self.entries("events.md"):
            if include_consumed or not _attr_true(e.attrs.get("consumed")):
                out.append(e)
        return out

    def event_rules_block(self) -> str:
        rules = self.event_rules()
        if not rules:
            return ""
        return ("# SCENARIO EVENT RULES (enforce these when their condition "
                "occurs; report fired rules via event_fired)\n\n"
                + "\n\n".join(e.render().strip() for e in rules))

    def mark_event_consumed(self, slug: str, consumed: bool = True) -> bool:
        """Flip a once-rule's consumed flag (undo flips it back)."""
        for e in self.entries("events.md"):
            if e.slug == slug:
                e.attrs["consumed"] = "true" if consumed else "false"
                self.upsert_entry("events.md", e)
                return True
        return False

    def opening_override(self) -> str:
        """A verbatim opening: the text under a '## Opening' heading in
        premise.md. When present, the engine uses it AS the opening scene
        instead of generating one (FictionLab's greeting message)."""
        lines = _strip_comments(self.read("premise.md")).splitlines()
        out: list[str] = []
        in_open = False
        for ln in lines:
            if ln.strip().lower().startswith("## opening"):
                in_open = True
            elif ln.startswith("## ") or ln.startswith("# "):
                if in_open:
                    break
                in_open = False
            elif in_open:
                out.append(ln)
        return "\n".join(out).strip()

    # --- response style (Wave 4) --------------------------------------------
    def reply_length(self) -> str:
        """This story's own reply length ("short", "medium" or "long"), or "" to follow the app's setting (D-086)."""
        value = self.world_state().get("response_length")
        return value if value in REPLY_LENGTHS else ""

    def custom_instructions(self) -> str:
        """The user-authored per-save style directives: everything below the
        `---` divider in custom-instructions.md."""
        text = self.read("custom-instructions.md")
        if "---" in text:
            text = text.split("---", 1)[1]
        return text.strip()

    def set_custom_instructions(self, content: str) -> None:
        """Replace the author's note, keeping whatever header sits above the
        `---`. The inverse of custom_instructions(), and the ONLY correct way to
        write it: replacing the whole file nukes the template's header (or the
        user's own), which custom_instructions() then reads back as part of the
        note on the next turn. Shared so the HTTP route and the desktop UI
        cannot drift — the pair that did drift (extract_json vs
        _first_json_object) is why this is a method and not a copied snippet."""
        existing = self.read("custom-instructions.md")
        head = existing.split("---", 1)[0] if "---" in existing \
            else "# Custom instructions (this save)\n\n"
        self.write("custom-instructions.md", head + "---\n" + str(content or ""))

    # --- hidden lore reveal (Wave 2; the one sanctioned md mutation) --------
    def set_hidden(self, slug: str, hidden: bool) -> Entry | None:
        """Flip an entry's hidden flag across all registries (threads included —
        a hidden quest must be revealable too). Returns the entry (post-flip) or
        None when the slug doesn't exist. Reversible by design — undo re-hides
        via the same call."""
        for rel in self.gated_registries() + ["threads.md"]:
            for e in self.entries(rel):
                if e.slug == slug:
                    e.attrs["hidden"] = "true" if hidden else "false"
                    self.upsert_entry(rel, e)
                    return e
        return None

    # --- fold state (app metadata; derived, not memory) ---
    def state(self) -> dict:
        try:
            return json.loads(self.read(".fold_state.json"))
        except (json.JSONDecodeError, FileNotFoundError):
            return {"folded_turns": 0, "folded_scenes": 0}

    def write_state(self, state: dict) -> None:
        self.write(".fold_state.json", json.dumps(state, indent=2))

    # --- snapshots (pre-fold safety / undo) ---
    # A snapshot dir is `YYYYmmdd-HHMMSS` with an optional `-NNN` de-dupe suffix.
    # Anything else in .snapshots/ (the per-reason pools) is not a restore point.
    def snapshot(self, keep: int = 5, reason: str = "fold") -> Path:
        """Copy the story's Markdown + state under .snapshots/.

        `reason` separates the retention pools. Pre-fold snapshots are the
        restore points a branch reaches back through, so they must not be
        evicted by on-demand ones (a few "redo this scene" clicks, all taken at
        the CURRENT turn, used to flush every older restore point and jump the
        earliest branchable turn forward by dozens).
        """
        root = self.dir / ".snapshots"
        snaps = root if reason == "fold" else root / reason
        snaps.mkdir(parents=True, exist_ok=True)
        base = time.strftime("%Y%m%d-%H%M%S")
        # Zero-padded: `-10` sorts before `-2` as text, which inverted the
        # retention order below and, past `keep` snapshots inside one second,
        # deleted the NEWEST instead of the oldest.
        dest, n = snaps / base, 1
        while dest.exists():  # two folds in the same second must not collide
            dest, n = snaps / f"{base}-{n:03d}", n + 1
        dest.mkdir(parents=True)
        extra = [self.path(".fold_state.json"), self.path("state.json")]
        for src in list(self.dir.rglob("*.md")) + extra:
            if not src.exists() or ".snapshots" in src.parts:
                continue
            rel = src.relative_to(self.dir)
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / rel)
        # Only timestamp dirs count for retention — never the sibling pools.
        existing = sorted(p for p in snaps.iterdir()
                          if p.is_dir() and _SNAP_NAME_RE.fullmatch(p.name))
        for old in existing[:-keep]:
            shutil.rmtree(old, ignore_errors=True)
        return dest

    # --- transcript (short-term source) ---
    @staticmethod
    def _render_turn(role: str, text: str) -> str:
        text = text.strip()
        if role == "player":
            block = "\n".join("> " + ln for ln in text.splitlines())
        else:
            block = text
        # Neutralize any '<!--' in the content so narration can't forge a turn
        # delimiter and split itself into bogus turns. Reversed in turns().
        block = block.replace("<!--", "<" + _ZW + "!--")
        return f"\n<!-- @{role} -->\n{block}\n"

    def append_turn(self, role: str, text: str) -> None:
        with self.path("transcript.md").open("a", encoding="utf-8") as f:
            f.write(self._render_turn(role, text))

    def drop_last_turns(self, k: int = 1) -> None:
        raw = self.read("transcript.md")
        idx = raw.find("<!-- @")
        header = raw[:idx] if idx != -1 else raw
        kept = self.turns()[:-k] if k else self.turns()
        body = "".join(self._render_turn(t["role"], t["text"]) for t in kept)
        self.write("transcript.md", header + body)

    def update_turn(self, i: int, text: str) -> bool:
        """Replace one turn's text in place (0-based over the full transcript).
        The in-place message editor (ST-03): rewriting Markdown is clean + honest.
        Folded summaries aren't retro-edited — same limitation ST has."""
        raw = self.read("transcript.md")
        idx = raw.find("<!-- @")
        header = raw[:idx] if idx != -1 else raw
        turns = self.turns()
        if not 0 <= i < len(turns):
            return False
        # An EMPTY body is not an edit, it is a delete — and a silently
        # corrupting one. _render_turn writes the marker and nothing after it,
        # so _TURN_RE's `\s*\n` eats the separator and its lookahead never
        # fires: the NEXT turn's raw `<!-- @player -->` marker gets absorbed as
        # this turn's prose, the transcript loses a turn, and since indices are
        # positions every later edit, swipe, branch point and events-log record
        # is off by one from there on. There is no delete-turn feature; the
        # editor sending "" (it only trims) must not become one.
        if not text.strip():
            return False
        turns[i]["text"] = text.strip()
        body = "".join(self._render_turn(t["role"], t["text"]) for t in turns)
        self.write("transcript.md", header + body)
        return True

    def turns(self) -> list[dict]:
        out = []
        for role, block in _TURN_RE.findall(self.read("transcript.md")):
            body = block.strip().replace("<" + _ZW + "!--", "<!--")
            if role == "player":
                body = "\n".join(ln[2:] if ln.startswith("> ") else ln
                                 for ln in body.splitlines()).strip()
            out.append({"role": role, "text": body})
        return out

    def recent_turns(self, n: int) -> list[dict]:
        return self.turns()[-n:]

    def turns_range(self, start: int, end: int) -> list[dict]:
        """Verbatim turns in the 1-based inclusive range [start, end] (the pointer a
        timeline line records). Clamps out-of-range bounds and returns [] if empty."""
        turns = self.turns()
        lo = max(1, int(start))
        hi = min(len(turns), int(end))
        return turns[lo - 1:hi] if lo <= hi else []

    def recall_turns(self, reference: str, max_turns: int = 12) -> str:
        """Resolve a reference to a turn range and return those turns verbatim — the
        on-demand detail lookup behind a timeline shorthand. `reference` may be an
        explicit range ("T6-10"/"6-10"), a scene slug ("scene-2"), or free text that
        matches a timeline line (e.g. an event name). Returns a not-found note if
        nothing resolves."""
        ref = (reference or "").strip()
        if not ref:
            return "Provide a reference: an event/keyword, a scene, or a range like T6-10."
        rng = _range_from_ref(ref, self.read("memory/timeline.md"),
                              self.entries("memory/scenes.md"))
        if rng is None:
            # Not on the timeline: search the story's own words for it (D-075)
            from .storysearch import StorySearch
            found = StorySearch(self).block(ref, len(self.turns()))
            if found:
                return f"No timeline entry matches '{reference}'. Passages in the story that match:\n{found}"
            return f"No timeline entry matches '{reference}'."
        turns = self.turns_range(*rng)
        if not turns:
            return f"Turn range T{rng[0]}-{rng[1]} is empty."
        head = f"Source turns T{rng[0]}-{rng[1]} (verbatim):"
        body = _turns_block(turns[:max_turns])
        return head + "\n\n" + body

    def _scenes_touching(self, slug: str, meta_keys: tuple[str, ...]) -> list[Entry]:
        """Episodes whose Wave-2 metadata attrs name `slug`."""
        out = []
        for sc in self.entries("memory/scenes.md"):
            meta = ",".join(sc.attrs.get(k, "") for k in meta_keys)
            if slug in {templates.slugify(p) for p in meta.split(",") if p.strip()}:
                out.append(sc)
        return out

    def recall_entity(self, name: str, max_scenes: int = 5) -> str:
        """Entity index lookup ("what happened with the innkeeper?"): the entry
        itself + every episode whose metadata names it, with turn pointers for
        verbatim drill-down via recall_turns."""
        slug = templates.slugify((name or "").strip())
        if not slug:
            return "Provide an entity name or slug."
        hit = self.index().resolve(slug)
        scenes = self._scenes_touching(slug, ("characters", "locations"))
        if hit is None and not scenes:
            return f"No entity or episode matches '{name}'."
        parts = []
        if hit is not None:
            parts.append(_masked_render(hit).strip())
        if scenes:
            parts.append("Episodes involving it (recall a T range for detail):")
            parts += [f"- [T{sc.attrs.get('turns', '?')}] {sc.title}: "
                      f"{sc.body.strip().splitlines()[0] if sc.body.strip() else ''}"
                      for sc in scenes[-max_scenes:]]
        return "\n".join(parts)

    def recall_quest(self, name: str, max_scenes: int = 5) -> str:
        """Quest/causal index lookup ("what advanced this quest?"): the thread
        entry + its live status + every episode whose metadata names it."""
        slug = templates.slugify((name or "").strip())
        if not slug:
            return "Provide a quest/thread name or slug."
        thread = next((e for e in self.entries("threads.md") if e.slug == slug),
                      None)
        status = self.world_state().get("quests", {}).get(slug, "")
        scenes = self._scenes_touching(slug, ("quests",))
        if thread is None and not scenes and not status:
            return f"No quest or episode matches '{name}'."
        parts = []
        if thread is not None:
            parts.append(_masked_render(thread).strip())
        if status:
            parts.append(f"Current status: {status}")
        if scenes:
            parts.append("Episodes that touched it (recall a T range for detail):")
            parts += [f"- [T{sc.attrs.get('turns', '?')}] {sc.title}: "
                      f"{sc.body.strip().splitlines()[0] if sc.body.strip() else ''}"
                      for sc in scenes[-max_scenes:]]
        return "\n".join(parts)

    def has_turns(self) -> bool:
        return bool(_TURN_RE.search(self.read("transcript.md")))

    # --- registry helpers ---
    def entries(self, rel: str) -> list[Entry]:
        return parse_entries(self.read(rel))

    def upsert_entry(self, rel: str, entry: Entry) -> None:
        self.write(rel, _replace_or_append(self.read(rel), entry))

    def remove_entry(self, rel: str, slug: str) -> bool:
        """Delete an entry by slug (used by RPG inventory_remove). Returns True if
        anything was removed."""
        text, removed = _remove_section(self.read(rel), slug)
        if removed:
            self.write(rel, text)
        return removed

    @staticmethod
    def _union_aliases(existing: Entry, new: Entry) -> list[str]:
        """The existing aliases (kept as they are: the author may have written them) then
        the new ones that are genuinely new, up to MAX_ALIASES. Nothing already there is
        dropped, so an old entry that is already over the cap stops growing, not shrinks."""
        out = list(dict.fromkeys(existing.aliases))
        taken = {name_key(existing.title), *(name_key(a) for a in out)}
        for a in new.aliases:
            if len(out) >= MAX_ALIASES:
                break
            if usable_alias(a, taken):
                out.append(a)
                taken.add(name_key(a))
        return out

    def merge_entry(self, rel: str, new: Entry, rewrite: bool = False) -> None:
        """Fold a promotion into an existing entry without clobbering identity.

        rewrite=False (Phase 2 default): append genuinely new detail to the body.
        rewrite=True (Phase 3): the summarizer was shown the current entry and
        returns the FULL rewritten body, so replace the body with it. Either way we
        union aliases, keep the highest importance, and update attrs (status/when/
        relationships), so nothing durable is silently lost."""
        existing = {e.slug: e for e in self.entries(rel)}.get(new.slug)
        if existing is None:
            self.upsert_entry(rel, new)
            return
        aliases = self._union_aliases(existing, new)
        importance = max(existing.importance, new.importance)
        if rewrite:
            body = new.body.strip() or existing.body
            # Managed keys are authoritative from the rewrite: the model was shown
            # the current entry and restates what is still true, so a dropped
            # relationship / when / status is an intentional clear, not a loss.
            #
            # NOT the ties. A model that leaves its `relationships:` line out is not retracting the ties, it is
            # forgetting them (D-058 measured 2 of 12), so merge_ties below keeps them whatever the rewrite says.
            managed = {"status", "when"}
            attrs = {k: v for k, v in existing.attrs.items() if k not in managed}
            attrs.update(new.attrs)
        else:
            attrs = {**existing.attrs, **new.attrs}
            body = existing.body
            addition = new.body.strip()
            if addition and addition not in body:
                body = (body + "\n\n" + addition).strip() if body else addition
        ties = merge_ties(existing.attrs.get("relationships", ""), new.attrs.get("relationships", ""), existing.slug)
        if ties:
            attrs["relationships"] = ties
        else:
            # Nothing survived (the only new tie was to the character itself): the raw line the update above copied
            # in must not stand in for it.
            attrs.pop("relationships", None)
        merged = Entry(existing.title or new.title, new.slug, aliases, importance,
                       attrs, body)
        self.upsert_entry(rel, merged)

    # --- in-world clock + world mutables (Phase 3, expanded Wave 1) ---
    def world_state(self) -> dict:
        try:
            data = json.loads(self.read("state.json"))
        except (json.JSONDecodeError, FileNotFoundError):
            data = None
        # Guard valid-but-wrong-shape JSON (e.g. a hand edit to {"time":"evening"}
        # or []) — degrade to the default rather than crashing every turn.
        if not isinstance(data, dict):
            data = {}
        return _world_defaults(data)

    def set_world_state(self, state: dict) -> None:
        self.write("state.json", json.dumps(state, indent=2))

    def clock_str(self) -> str:
        t = self.world_state().get("time", {})
        if not isinstance(t, dict):
            t = {}
        parts = []
        if t.get("day") is not None:
            parts.append(f"Day {t['day']}")
        if t.get("phase"):
            parts.append(str(t["phase"]))
        if t.get("weather"):
            parts.append(str(t["weather"]))
        s = ", ".join(parts)
        if t.get("note"):
            s = f"{s} — {t['note']}".strip(" —")
        # ONE LINE, bounded, at the point every reader shares. The fold sanitises
        # the values IT writes into state["time"], but two other writers do not —
        # the Memory editor (state.json is editable and only validated as JSON)
        # and new_save's start_time. A newline reaching here ends up in a scene's
        # `when:` attr, which renders BEFORE the episode index, so parse_entries
        # stops there and characters/locations/quests become body prose:
        # recall_entity and recall_quest go dead for every scene folded while the
        # note is set, silently, and a fold is one-way.
        return " ".join(s.split())[:200]

    # --- events log (Wave 1; SPEC-V2 §1.4) ---
    def append_event_log(self, record: dict) -> None:
        """Append one JSONL record to memory/events.jsonl — the per-turn validated
        envelope. Replay from the save's baseline reproduces the state exactly
        (rolls are seed+nonce deterministic), which is what W4 branching builds on."""
        path = self.dir / "memory" / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def log_degraded(self, stage: str, reason: str) -> None:
        """Record that something silently fell back, to memory/health.jsonl.

        The engine is deliberately forgiving — a failed retriever, fold, macro or
        regex rule must never break a turn — but `except: pass` also meant a
        feature could report "enabled" while doing nothing for weeks (semantic
        recall did exactly that against a provider with no embeddings endpoint).
        Degrading is fine; degrading INVISIBLY is not. Bounded to the last 200
        lines so it can never grow without limit."""
        path = self.dir / "memory" / "health.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            rec = {"turn": len(self.turns()), "stage": str(stage),
                   "reason": str(reason)[:300]}
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > 200:
                path.write_text("\n".join(lines[-200:]) + "\n", encoding="utf-8")
        except OSError:
            pass          # health logging must never itself break a turn

    def health(self, limit: int = 20) -> list[dict]:
        """The most recent degraded passes, newest first."""
        try:
            lines = (self.dir / "memory" / "health.jsonl").read_text(
                encoding="utf-8").splitlines()
        except (OSError, FileNotFoundError):
            return []
        out = []
        for ln in reversed(lines):
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
            if len(out) >= limit:
                break
        return out

    # --- token accounting -------------------------------------------------
    def log_usage(self, rec: dict) -> None:
        """Append one model call's real token counts to memory/usage.jsonl.

        Not an estimate: these are the provider's own numbers, off the usage
        frame at the end of the stream. Per STAGE, so the price of the optional
        brains (director, lore-keeper, folds, the chapter planner) is a fact you
        can read rather than something you infer from the bill at month end.

        Unbounded ledgers rot, so this keeps the last 500 calls — enough to see
        a story's shape — while `usage_total` keeps a running sum that survives
        the trimming, so lifetime totals stay correct.
        """
        path = self.dir / "memory" / "usage.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {"turn": len(self.turns()),
                   "stage": str(rec.get("stage", "?"))[:24],
                   "model": str(rec.get("model", ""))[:64],
                   "in": int(rec.get("in", 0)), "out": int(rec.get("out", 0))}
            if rec.get("cached"):
                row["cached"] = int(rec["cached"])
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            self._bump_usage_total(row)
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > 500:
                path.write_text("\n".join(lines[-500:]) + "\n", encoding="utf-8")
        except OSError:
            pass          # accounting must never break a turn

    def _bump_usage_total(self, row: dict) -> None:
        """Lifetime sums, kept beside the ledger so trimming can't lose them."""
        path = self.dir / "memory" / "usage-total.json"
        try:
            try:
                tot = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(tot, dict):
                    tot = {}
            except (OSError, FileNotFoundError, json.JSONDecodeError):
                tot = {}
            by = tot.setdefault("by_stage", {})
            slot = by.setdefault(row["stage"], {"in": 0, "out": 0, "calls": 0})
            slot["in"] += row["in"]
            slot["out"] += row["out"]
            slot["calls"] += 1
            tot["in"] = tot.get("in", 0) + row["in"]
            tot["out"] = tot.get("out", 0) + row["out"]
            tot["cached"] = tot.get("cached", 0) + int(row.get("cached", 0))
            tot["calls"] = tot.get("calls", 0) + 1
            path.write_text(json.dumps(tot, indent=1), encoding="utf-8")
        except OSError:
            pass

    def usage_total(self) -> dict:
        """Lifetime token totals for this story, overall and per stage."""
        try:
            tot = json.loads(
                (self.dir / "memory" / "usage-total.json").read_text(encoding="utf-8"))
        except (OSError, FileNotFoundError, json.JSONDecodeError):
            return {"in": 0, "out": 0, "cached": 0, "calls": 0, "by_stage": {}}
        return tot if isinstance(tot, dict) else {
            "in": 0, "out": 0, "cached": 0, "calls": 0, "by_stage": {}}

    def usage(self, limit: int = 60) -> list[dict]:
        """The most recent model calls, newest first."""
        try:
            lines = (self.dir / "memory" / "usage.jsonl").read_text(
                encoding="utf-8").splitlines()
        except (OSError, FileNotFoundError):
            return []
        out = []
        for ln in reversed(lines):
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
            if len(out) >= limit:
                break
        return out

    def usage_for_turn(self, turn: int) -> dict:
        """What one turn cost, summed across every stage it triggered."""
        rows = [r for r in self.usage(limit=500) if r.get("turn") == turn]
        return {"in": sum(int(r.get("in", 0)) for r in rows),
                "out": sum(int(r.get("out", 0)) for r in rows),
                "calls": len(rows)}

    def trim_folds_to_transcript(self) -> None:
        """Drop folds describing turns the transcript no longer has, then
        re-derive the fold pointers from what actually survived.

        Undo shrinks the transcript on every press. Rolling back MECHANICS is
        single-level by design, but the transcript keeps shrinking, and once it
        shrinks past a fold boundary two things break silently: the fold pointer
        sits beyond the end (so the turns that replace the dropped ones are never
        summarized — they simply vanish from memory), and a scene summarizing the
        retracted turns stays in context as canon. Branching already does this;
        undo/retry must too."""
        uncovered = _filter_folds_after(self, len(self.turns()))
        _reconcile_fold_state(self, uncovered)
        _forget_unfolded_memories(self)

    def truncate_event_log(self, max_turn: int) -> None:
        """Drop records logged past the transcript's current end. Undo/retry
        truncate the transcript — a stale envelope surviving here would be
        double-applied by the next branch replay."""
        path = self.dir / "memory" / "events.jsonl"
        if not path.exists():
            return
        kept = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("turn", 0) <= max_turn:
                kept.append(rec)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                                for r in kept), encoding="utf-8")

    def event_log_count(self) -> int:
        """How many records the ledger holds right now."""
        path = self.dir / "memory" / "events.jsonl"
        if not path.exists():
            return 0
        return sum(1 for ln in path.read_text(encoding="utf-8").splitlines()
                   if ln.strip())

    def drop_event_log_after(self, count: int) -> None:
        """Keep only the first `count` records.

        Counting, not turn indexes: an exchange that stores no turn logs its
        envelope against the PREVIOUS turn's index, so two records collide there
        and `truncate_event_log` — which keeps everything at or below a turn
        number — cannot separate them. An aborted exchange knows exactly how many
        records existed before it started, and that is unambiguous."""
        path = self.dir / "memory" / "events.jsonl"
        if not path.exists():
            return
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
        if len(lines) <= count:
            return
        path.write_text("".join(ln + "\n" for ln in lines[:count]),
                        encoding="utf-8")

    def clamp_event_log_to_transcript(self) -> bool:
        """Pull any record whose turn index points PAST the transcript's end back
        onto the last real turn. Returns whether anything moved.

        The quad pipeline resolves its envelope before the Narrator writes, so it
        logs with the index the narrator turn is ABOUT to get. When the Writer
        returns nothing that turn is never appended, and the record is stranded
        one past the end: `truncate_event_log` then deletes it and a branch replay
        filters it out, while state.json keeps the deltas it describes. Invariant
        3 says the ledger and the state agree, and a silently lost envelope is the
        exact class of bug branching cannot recover from."""
        path = self.dir / "memory" / "events.jsonl"
        if not path.exists():
            return False
        # Never below 1. Turn 0 is the reserved genesis index, and branch()
        # filters `snap_turns < turn <= turn_n` with snap_turns == 0 — so a
        # record parked on 0 can never be replayed at ANY branch point. Clamping
        # an emptied transcript down to 0 moved the very failure this method
        # prevents (a branch with different flags from its source) from "past the
        # end" to "index 0". 1 is the lowest index a branch can reach.
        end = max(1, len(self.turns()))
        out, changed = [], False
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                out.append(line)          # leave corrupt lines exactly as found
                continue
            if isinstance(rec, dict) and rec.get("turn", 0) > end:
                rec["turn"] = end
                changed = True
                out.append(json.dumps(rec, ensure_ascii=False))
            else:
                out.append(line)
        if changed:
            path.write_text("".join(ln + "\n" for ln in out), encoding="utf-8")
        return changed

    # --- RPG module state (Phase 4; lives in state.json under "rpg") ---
    def rpg_state(self) -> dict:
        rpg = self.world_state().get("rpg")
        return rpg if isinstance(rpg, dict) else {}

    def set_rpg_state(self, rpg: dict) -> None:
        state = self.world_state()
        state["rpg"] = rpg
        self.set_world_state(state)

    def rpg_enabled(self) -> bool:
        return bool(self.rpg_state().get("enabled"))

    def resolve_location(self, name: str) -> "Entry | None":
        """Match a free-text location name to a known locations.md entry by slug,
        title, or alias (case-insensitive). Returns None when nothing matches — the
        name is then kept as free text. Lets an emitted `location` delta normalize
        to its canonical name AND light up that place's lorebook entry (assemble
        force-activates the current location so its details stay in play)."""
        name = (name or "").strip()
        if not name:
            return None
        want = templates.slugify(name)
        low = name.lower()
        for e in self.entries("locations.md"):
            if e.slug == want or e.title.strip().lower() == low \
                    or any(str(a).strip().lower() == low for a in e.aliases):
                return e
        return None

    def index(self) -> "MemoryIndex":
        return MemoryIndex(self)

    def lookup(self, query: str, limit: int = 4) -> str:
        """Free-text search over all entries (used by the LLM lookup tool).
        Hidden entries come back MASKED — the recall tools feed the Writer, so
        a full render here would bypass the Secrets foreshadow framing."""
        hits = self.index().find(query)[:limit]
        if not hits:
            return f"No memory entries match '{query}'."
        return "\n\n".join(_masked_render(e) for _, e in hits)

    # --- context assembly (narrator prompt) ---
    def _entry_activates(self, e: "Entry", haystack: str, seed: int,
                         turn_index: int, recent: list[str],
                         player_now: str, gate_text: str | None = None) -> bool:
        """A non-forced entry's trigger decision, incl. the Tier-2 gates.
        (pinned/critical entries bypass this — they're always in.)

        Timed effects (ST-10) are derived purely from the transcript — no mutable
        counters — so they stay replay-safe and survive retries. `recent` is the
        list of committed turn texts (lowercased); `player_now` is the pending
        action; `turn_index` is the committed message count."""
        # The SUPPRESSION gates always judge what was actually said, never the
        # text used to fire the entry. In the recursion pass `haystack` is the
        # bodies of recurse:true entries, so `triggers_not: dead` was tested
        # against that fuel instead of the story — and an entry the player had
        # explicitly suppressed came back whenever a recursing entry mentioned it.
        gates = gate_text if gate_text is not None else haystack
        toks = e.triggers()
        # ST-10 delay: dormant until at least N messages exist.
        delay = e.delay()
        if delay is not None and turn_index < delay:
            return False
        # primary: title / slug / aliases / `triggers:` (any hit in context)
        primary = any(trigger_hit(tok, haystack) for tok in toks)
        # ST-10 sticky: keep active if triggered within the last N messages, even
        # once it has scrolled out of the immediate context window.
        from_sticky = False
        sticky = e.sticky()
        if not primary and sticky:
            window = " ".join(recent[-sticky:])
            if any(trigger_hit(tok, window) for tok in toks):
                primary, from_sticky = True, True
        if not primary:
            return False
        # ST-13 secondary keys: ALL of triggers_all must also hit...
        reqs = e.triggers_all()
        # triggers_all is an INCLUSION gate, so it judges the same text the entry
        # fired on. Only the suppression gate below uses `gates`. Routing both
        # through it made ST-14 unsatisfiable: in the recursion pass the primary
        # key matched the fuel while the AND-key was required in the story, which
        # is exactly the case recursion exists to serve.
        if reqs and not all(trigger_hit(tok, haystack) for tok in reqs):
            return False
        # ...and NONE of triggers_not may be present.
        if any(trigger_hit(tok, gates) for tok in e.triggers_not()):
            return False
        # ST-10 cooldown: after firing, stay quiet for N messages unless the
        # player re-mentions it in the current action.
        cooldown = e.cooldown()
        if cooldown and not any(trigger_hit(tok, player_now) for tok in toks):
            prior = " ".join(recent[-cooldown:])
            if any(trigger_hit(tok, prior) for tok in toks):
                return False
        # ST-11 probability: reproducible per (story seed, turn, entry) so a
        # retry of the same turn keeps the same activations. chance>=100 → always.
        # A sticky continuation skips the roll — `chance` gates the INITIAL fire
        # only; otherwise a stuck entry would flicker as the per-turn roll re-rolls.
        chance = e.chance()
        if not from_sticky and chance is not None and chance < 100:
            rng = random.Random(f"{seed}-{turn_index}-{e.slug}-chance")
            if rng.randint(1, 100) > chance:
                return False
        return True

    def _collapse_groups(self, candidates: list, seed: int, turn_index: int,
                         always_slug: str | None = None) -> list:
        """ST-12: for each inclusion group among the activated candidates, keep a
        single winner chosen by seeded weighted random (weight = weight_factor x
        importance). Ungrouped candidates pass through untouched. Seeded by
        (seed, turn, group) so a retry of the same turn keeps the same winner."""
        groups: dict[str, list] = {}
        out = []
        for c in candidates:
            e = c[2]
            # pinned/critical are ALWAYS in — they never enter the group lottery,
            # or an "always present" entry could lose it and vanish. The place the
            # player is STANDING IN is force-activated on exactly the same footing,
            # so it needs the same exemption: with several locations sharing a
            # group, the current one could lose the lottery and the room the scene
            # is set in would drop out of context entirely.
            g = "" if (e.pinned() or e.weight() == "critical"
                       or (always_slug and e.slug == always_slug)) else e.group()
            (groups.setdefault(g, []) if g else out).append(c)
        for name, members in groups.items():
            if len(members) == 1:
                out.append(members[0])
                continue
            weights = [max(0.0, m[2].weight_factor() * m[2].importance)
                       for m in members]
            rng = random.Random(f"{seed}-{turn_index}-{name}-group")
            out.append(rng.choices(members, weights=weights, k=1)[0]
                       if sum(weights) > 0 else members[0])
        return out

    def _recursion_pass(self, picked: dict, matched_slugs: set, by_slug: dict,
                        seed: int, turn_index: int, recent: list[str],
                        player_now: str, used_lore: int, lore_budget: int,
                        haystack: str = "") -> int:
        """ST-14: entries flagged `recurse: true` let their body activate further
        entries — exactly one extra pass. The newly-activated entries do NOT
        recurse (depth cap 1). Hidden/pinned/critical stay out of the pass. Extras
        respect the remaining lore budget. Returns the updated used_lore."""
        fuel = " ".join(e.body for group in picked.values() for e in group
                        if e.recurse()).lower()
        if not fuel.strip():
            return used_lore
        extra: list[tuple[float, str, Entry]] = []
        for slug, (rel, e) in by_slug.items():
            if slug in matched_slugs or e.hidden() or e.pinned() \
                    or e.weight() == "critical":
                continue
            # Fire on the FUEL, but judge the suppression gates on the real story
            # text — otherwise triggers_not is evaluated against the very bodies
            # doing the recursing and never suppresses anything.
            if self._entry_activates(e, fuel, seed, turn_index, recent,
                                     player_now, gate_text=haystack):
                extra.append((e.weight_factor() * e.importance, rel, e))
        extra.sort(key=lambda c: c[0], reverse=True)
        # ST-12 still holds through recursion: at most one member per inclusion
        # group survives (counting any group already represented in the first pass).
        picked_groups = {e.group() for grp in picked.values() for e in grp
                         if e.group()}
        for _score, rel, e in extra:
            g = e.group()
            if g and g in picked_groups:
                continue
            block = len(e.render())
            if used_lore + block > lore_budget:
                break
            picked.setdefault(rel, []).append(e)
            matched_slugs.add(e.slug)
            used_lore += block
            if g:
                picked_groups.add(g)
        return used_lore

    # What one turn may follow. Enough for a two-hop question, small enough that a crowded scene cannot fill the prompt.
    FOLLOW_PER_ENTRY = 4
    FOLLOW_TOTAL = 6
    FOLLOW_LINE = 320            # characters of one linked line

    # A connected entry that the action also activated ranks this much higher for the lore budget (FictionLab's co-activation, D-074).
    # An activated entry scores at most weight 2 x importance 5 = 10, so the boost cannot reach the 100 that skips the budget.
    LINK_BOOST = 1.25

    def _web(self, a: "_Assembly", by_slug: dict) -> list:
        """The lore web's edges for this turn, built once (D-074)."""
        if a.web is None:
            from .loreweb import edges_of                      # loreweb reads this module, so it is imported where it is used
            a.web = edges_of({slug: e for slug, (_rel, e) in by_slug.items()})
        return a.web

    def _boost_connected(self, a: "_Assembly", candidates: list, by_slug: dict) -> list:
        """Candidates joined to another candidate by the web (not a mere mention) rank higher for the budget."""
        from .loreweb import FOLLOWED
        active = {e.slug for _score, _rel, e in candidates}
        joined: set[str] = set()
        for edge in self._web(a, by_slug):
            if edge.kind in FOLLOWED and edge.src in active and edge.dst in active:
                joined |= {edge.src, edge.dst}
        return [(score * self.LINK_BOOST if e.slug in joined and score < 100 else score, rel, e) for score, rel, e in candidates]

    def _follow_links(self, a: "_Assembly", picked: dict, by_slug: dict, turn_index: int,
                      used_lore: int, lore_budget: float) -> int:
        """Follow ONE hop of the lore web from what activated, in either direction (D-059, two-way since D-074).

        Name-keyed activation finds an entry only when the story names it, so "who is the sister of the person who
        carries the brass lamp key" put the key in the prompt and never its holder, and the answer sat in the holder's
        `relationships:` line, one link away (D-058: two-hop evidence reached the prompt 0 of 10 times). Following only
        what an entry states missed the other half: naming the holder never brought the key. So every holder, tie and
        `links:` edge touching an activated entry is walked, what the entry itself states first. A followed entry is
        shown as ONE short line (its name, why it is here when the activated entry does not say so, its ties, a little of
        what it is), not its whole sheet, in its own "Linked" section, and it is never followed again (depth 1, as the
        recursion pass). Everything is a property of the files and the text so far, so a retry of the turn follows the
        same links (invariant 5).

        What is not followed: a hidden entry, in either direction (a secret stays in its own block, and a link must not
        give it away), one already in the prompt, the player, an entry the author's own gates hold back (`delay`,
        `chance: 0`, `triggers_not`), a mere `[[mention]]`, and anything past FOLLOW_PER_ENTRY per source or
        FOLLOW_TOTAL per turn. The player's sheet is not in any registry this reads, so a tie to the player resolves to
        nothing. Returns the updated used_lore."""
        from .loreweb import fact, neighbours, resolver
        entries = {slug: e for slug, (_rel, e) in by_slug.items()}
        resolve = resolver(entries)

        def speakable(slug: str) -> bool:
            e = entries[slug]
            if e.hidden() or e.chance() == 0:
                return False
            dly = e.delay()
            if dly is not None and turn_index < dly:
                return False
            return not any(trigger_hit(tok, a.haystack) for tok in e.triggers_not())

        web = self._web(a, by_slug)
        lines: list[str] = []
        for group in list(picked.values()):
            for src in group:
                taken = 0
                for edge, other, outgoing in neighbours(src.slug, web):
                    if taken >= self.FOLLOW_PER_ENTRY or len(a.followed) >= self.FOLLOW_TOTAL:
                        break
                    # `src` is itself in matched_slugs; the web holds no edge from an entry to itself.
                    if other in a.matched_slugs or other in a.followed or not speakable(other):
                        continue
                    why = "" if outgoing else fact(edge, entries)        # what src states is already in its own entry
                    line = self._linked_line(entries[other], entries, resolve, speakable, why, "" if outgoing else src.slug)
                    if used_lore + len(line) > lore_budget:
                        continue
                    lines.append(line)
                    a.followed.add(other)
                    used_lore += len(line)
                    taken += 1
        if lines:
            a.sections.append((2, "Linked to what is in play (what it is connected to)", "\n".join(lines)))
        return used_lore

    def _linked_line(self, e: "Entry", entries: dict, resolve, speakable, why: str = "", said: str = "") -> str:
        """One followed entry on one line: its name and slug, why it is here (`why`, a fact the activated entry does not state), its
        ties with the other people's names beside their slugs (not the one `why` already says, and never one to a hidden or held-back
        entry), then a little of what it is. The ties come first, because they are why it was followed."""
        ties = []
        for other, note in e.relationships():
            slug = resolve(other)
            if slug and (slug == said and why or not speakable(slug)):
                continue
            who = f"{entries[slug].title} ({slug})" if slug else other     # a name beside the slug when there is one
            ties.append(f"{who}: {note}" if note else who)
            if len(ties) >= self.FOLLOW_PER_ENTRY:
                break
        head = f"{e.title} ({e.slug})"
        if why:
            head += ". " + why
        if ties:
            head += ". Ties: " + "; ".join(ties)
        first = e.body.strip().splitlines()[0] if e.body.strip() else ""
        about = e.attrs.get("status") or first
        line = head + (". " + about if about else "")
        return line if len(line) <= self.FOLLOW_LINE else line[:self.FOLLOW_LINE].rsplit(" ", 1)[0]

    def assemble(self, history: list[dict], player_input: str,
                 scenes_tail: int = 4, budget_tokens: int = 8000,
                 retriever=None, follow_links: bool = False) -> list[dict]:
        """Build the per-turn message list for the narrator (the legacy layout: everything in the system message).

        Four stages, in order, each owning one phase and handing the rest along
        in an `_Assembly` (see below): read the story's own files, activate the
        lorebook against what was just said, surface anything named but not yet
        activated, then fit it all into the budget.
        """
        return self.assemble_parts(history, player_input, scenes_tail, budget_tokens, retriever, follow_links)[0]

    def assemble_parts(self, history: list[dict], player_input: str,
                       scenes_tail: int = 4, budget_tokens: int = 8000,
                       retriever=None, follow_links: bool = False,
                       layout: str = "legacy", earlier: str = "",
                       memories: bool = True, voices: bool = False) -> tuple[list[dict], str]:
        """`assemble`, and the per-turn text the cache layout (D-072) sets aside: (messages, volatile). In the legacy layout `volatile` is
        always "". The caller puts it in a system message just before the player's action. `earlier` is the story search's passages
        (D-075), already written as lines."""
        a = _Assembly(history=history, player_input=player_input,
                      scenes_tail=scenes_tail, budget_tokens=budget_tokens,
                      retriever=retriever, idx=self.index(),
                      follow_links=bool(follow_links), memories=bool(memories), voices=bool(voices),
                      layout="cache" if layout == "cache" else "legacy")
        self._gather_sections(a)
        self._activate_lore(a)
        self._resolve_references(a)
        if earlier:                       # found for this action, so it is per-turn (rank 2) and the first to give way under budget (3)
            a.sections.append((3, EARLIER_TITLE, earlier))
        messages = self._pack_budget(a)
        return messages, a.volatile

    # --- assemble stage 1: the story's own files ---------------------------
    def _gather_sections(self, a: "_Assembly") -> None:
        """Premise, player, world, threads, arc, facts, beats, plan, scenes,
        timeline — everything that comes straight off disk, no activation."""
        history, player_input = a.history, a.player_input
        budget_tokens = a.budget_tokens
        a.writer_rules = self.read("writer-rules.md").strip()
        haystack = (" ".join(t["text"] for t in history) + " " + player_input).lower()
        a.haystack = haystack

        # sections: (priority, title, body). priority 0 = always keep.
        sections = a.sections
        premise = _premise_prose(self.read("premise.md"))
        if premise:
            sections.append((0, "Premise", premise))
        player = a.player = self.entries("player.md")
        if player:
            sections.append((0, "You", "\n\n".join(e.render() for e in player)))
        else:
            # Robustness: if the user wrote player.md as freeform prose without a
            # "## You {#player}" entry heading, it still MUST reach the model —
            # otherwise it silently vanishes ("the AI ignored my player.md").
            raw_player = _strip_h1(self.read("player.md"))
            if raw_player:
                sections.append((0, "You", raw_player))
        # What the author changed (D-089): always in, because it overrides anything older that disagrees, the recent turns
        # included.
        from . import retcon
        changed = retcon.lines_for_prompt(self)
        if changed:
            sections.append((0, AUTHOR_CHANGES_TITLE, changed))
        clock = a.clock = self.clock_str()
        loc = self.world_state().get("player", {}).get("location", "")
        # The place the player is IN should always be in context so its details
        # stay in play — resolve it to a known location entry and force-activate
        # that entry in the lorebook pass below (dedupe + budget handled there).
        loc_entry = self.resolve_location(loc) if loc else None
        a.current_loc_slug = loc_entry.slug if loc_entry else None
        if clock or loc:
            now = ("Current in-world time: " + clock) if clock else ""
            if loc:
                now = (now + "\n" if now else "") + "Current location: " + loc
            sections.append((1, "Time", now))
        world = _strip_h1(self.read("world-bible.md"))
        if world:
            sections.append((1, "World", world))
        open_threads = a.open_threads = [
            e for e in self.entries("threads.md")
            if e.attrs.get("status", "open").lower() != "resolved"
            and not e.hidden()]
        if open_threads:
            # BOUNDED, like the facts list below: threads accumulate for the whole
            # story and never shrink, so an unbounded block quietly ate the budget
            # that recent scenes / the timeline / the characters actually on stage
            # needed (measured live: 21 threads = 10k chars crowding all of them
            # out). Most important first, whole entries only, then a one-line
            # index of the rest so nothing silently disappears.
            ranked = sorted(open_threads, key=lambda e: -e.importance)
            cap = max(1200, int(budget_tokens * 4 * 0.12))
            kept, used_t = [], 0
            for e in ranked:
                block = e.render()
                if kept and used_t + len(block) > cap:
                    continue
                kept.append(e)
                used_t += len(block)
            body = "\n\n".join(e.render() for e in kept)
            rest = [e for e in ranked if e not in kept]
            if rest:
                body += ("\n\nAlso open (ask memory for detail): "
                         + ", ".join(f"{e.title} [[thread:{e.slug}]]" for e in rest))
            sections.append((1, "Open threads", body))
        arc = a.arc = _strip_h1(self.read("memory/arc.md"))
        if arc:
            sections.append((1, "Story so far (arc)", arc))
        # Newest 50 facts only: the file is append-only, and an unbounded list
        # would slowly squeeze the lorebook out of the budget.
        facts = self.facts()[-50:]
        if facts:
            sections.append((1, "Established facts (timeless truths)",
                             "\n".join(f"- {f}" for f in facts)))
        beats = self.beats()
        if beats:
            cur = self.world_state().get("beat")
            cur = cur if isinstance(cur, int) and 0 <= cur < len(beats) else 0
            sections.append((1, "Story beat (pacing)",
                             f"Beat {cur + 1}/{len(beats)}: {beats[cur]}\n"
                             "(advance with the beat_advance delta once its "
                             "goal lands — never skip ahead in prose)"))
        outline = self.outline_block()
        if outline:
            sections.append((1, "Story structure (chapter plan)", outline))
        chat_tail = self.companion_chat_tail()
        if chat_tail:
            sections.append((3, "Companion side-chat (recent, private)",
                             chat_tail))
        # Last N SCENES (entries), not paragraphs — an entry renders as two
        # paragraphs, so the paragraph count showed half the intended tail and
        # desynced from the related-scenes exclusion below.
        scene_entries = self.entries("memory/scenes.md")
        if scene_entries:
            scenes = "\n\n".join(e.render().strip()
                                 for e in scene_entries[-a.scenes_tail:])
        else:
            scenes = _recent_paragraphs(self.read("memory/scenes.md"),
                                        a.scenes_tail)
        a.scenes = scenes
        # Priority 1, not 2: the folded scenes ARE the story's short-term memory —
        # they stand in for the raw turns that scrolled out. Losing them to a
        # lower-value block (measured: a tight budget kept 21 open threads and
        # dropped every recent scene) breaks continuity far worse than trimming
        # lore does.
        if scenes:
            sections.append((1, "Recent scenes", scenes))
        # Newest lines only: the timeline is append-only and grows without bound
        # (8k chars by turn 234), so an unbounded block squeezes out live lore.
        tl_lines = [ln for ln in self.read("memory/timeline.md").splitlines()
                    if ln.lstrip().startswith("- [T")]
        if tl_lines:
            tl_cap = max(20, int(budget_tokens * 4 * 0.06) // 90)
            shown = tl_lines[-tl_cap:]
            head = ("(earlier turns folded into the arc above)\n"
                    if len(shown) < len(tl_lines) else "")
            sections.append((2, "Timeline (shorthand; recall a [T..] range for detail)",
                             head + "\n".join(shown)))

    # --- assemble stage 2: the lorebook ------------------------------------
    def _activate_lore(self, a: "_Assembly") -> None:
        """Lorebook activation (Wave 2 + Tier 2) and the related-scenes recall
        that rides on which entities just activated.

        pinned/critical entries are ALWAYS in; the rest activate on a trigger
        match (title/slug/aliases + the `triggers:` attr), refined by the
        optional Tier-2 gates (secondary keys ST-13, probability ST-11), and
        compete for a lore budget ranked by weight x importance. Hidden entries
        never join the normal sections — they get their own foreshadow block.
        turn_index + seed make the probability roll reproducible across a retry
        of the same turn (replay-safe, like the RPG dice).
        """
        sections, haystack = a.sections, a.haystack
        player, retriever = a.player, a.retriever
        budget_tokens, scenes_tail = a.budget_tokens, a.scenes_tail
        current_loc_slug = a.current_loc_slug
        all_turns = self.turns()
        turn_index = a.turn_index = len(all_turns)
        recent_texts = [t.get("text", "").lower() for t in all_turns]
        player_now = a.player_input.lower()
        # A hand-edited state.json may carry a malformed rpg block (null, a list,
        # a non-int seed) — degrade to seed 0 (still deterministic) rather than
        # crashing every turn.
        rpg_block = self.world_state().get("rpg")
        try:
            seed = int(rpg_block.get("seed", 0)) if isinstance(rpg_block, dict) else 0
        except (TypeError, ValueError):
            seed = 0
        a.seed = seed
        matched_slugs = a.matched_slugs
        candidates: list[tuple[float, str, Entry]] = []   # (score, rel, entry)
        hidden_hits: list[Entry] = []
        by_slug: dict[str, tuple[str, Entry]] = {}
        for rel in self.gated_registries():
            for e in self.entries(rel):
                by_slug.setdefault(e.slug, (rel, e))
                always = (e.pinned() or e.weight() == "critical"
                          or e.slug == current_loc_slug)
                hit = always or self._entry_activates(
                    e, haystack, seed, turn_index, recent_texts, player_now)
                if not hit:
                    continue
                if e.hidden():
                    hidden_hits.append(e)
                    continue
                score = e.weight_factor() * e.importance + (100 if always else 0)
                candidates.append((score, rel, e))
        # ST-17: semantic-triggered lore. Only when at least one entry opts into
        # `semantic: true` do we spend an extra retriever pass here — kept separate
        # from the "Recalled" pass below so the common case stays a single call and
        # the Recalled top-K isn't diluted by already-activated slugs. Promotion
        # honors the HARD gates (hidden stays hidden, `triggers_not` suppresses,
        # `chance:0` never fires, `delay` holds) but not the keyword gate itself —
        # activating without keywords is the whole point of semantic triggering.
        if retriever is not None and any(e.semantic()
                                         for _s, (_r, e) in by_slug.items()):
            already = {c[2].slug for c in candidates}
            # Exclude everything that can NEVER be promoted here, so the top-K
            # slots go to entries that actually could be. The retriever ranks by
            # global salience and knows nothing about the `semantic` flag, so a
            # flagged entry outranked by K ordinary ones never reached this loop
            # at all: ST-17 fired or not depending on unrelated entries.
            eligible = {s for s, (_r, e) in by_slug.items()
                        if e.semantic() and not e.hidden()}
            # Everything the index can return, minus what may be promoted. The
            # vector index embeds threads.md and memory/scenes.md too, and those
            # slugs are not in by_slug — so they still consumed the top-K slots,
            # which on a mature save is mostly scene summaries (long narrative
            # prose, the highest-similarity rows there are).
            everything = (set(a.idx.entries)
                          | {e.slug for e in self.entries("memory/scenes.md")})
            exclude = ({e.slug for e in player} | already
                       | (everything | set(by_slug)) - eligible)
            for e in retriever(haystack, exclude):
                if not (e.semantic() and not e.hidden() and e.slug in by_slug):
                    continue
                if e.slug in already or e.chance() == 0:
                    continue
                dly = e.delay()
                if dly is not None and turn_index < dly:
                    continue
                if any(trigger_hit(tok, haystack) for tok in e.triggers_not()):
                    continue
                rel = by_slug[e.slug][0]
                candidates.append((e.weight_factor() * e.importance, rel, e))
                already.add(e.slug)
        # ST-12: mutually-exclusive inclusion groups collapse to one winner each
        # (weighted) before the budget competition.
        # ONE lottery over hidden and visible members together. Hidden hits are
        # diverted into their own list above, before this line, so they used to
        # skip the lottery entirely: three `hidden: true, group: twist` variants
        # of one secret all shipped in the same Secrets block, contradicting each
        # other — the exact harm `group:` exists to prevent. Running a SECOND
        # lottery over the hidden list alone (the first attempt at this) still
        # let a group with one hidden and one visible member emit both: mutual
        # exclusion has to be decided across the whole group, not per list.
        # D-001's pinned/critical exemption lives inside _collapse_groups, so
        # routing everything through it keeps that decision intact.
        # Split back by IDENTITY, not by slug. Slugs are unique within a
        # registry, not across them, so keying on the slug relabelled a public
        # `locations.md` entry as an unrevealed secret whenever a hidden entry in
        # another file happened to share its name: the Locations section
        # disappeared and ordinary geography was handed to the Writer under
        # "never state this outright". `e.hidden()` is the actual question.
        collapsed = self._collapse_groups(
            candidates + [(e.weight_factor() * e.importance, "", e)
                          for e in hidden_hits],
            seed, turn_index, always_slug=current_loc_slug)
        candidates = [c for c in collapsed if not c[2].hidden()]
        hidden_hits = [c[2] for c in collapsed if c[2].hidden()]
        if a.follow_links:                      # the lore web (D-074): entries joined to each other rank higher together
            candidates = self._boost_connected(a, candidates, by_slug)
        candidates.sort(key=lambda c: c[0], reverse=True)
        lore_budget = budget_tokens * 4 * 0.45   # chars; lore may use just under half
        picked: dict[str, list[Entry]] = {}
        linked_wanted = a.linked_wanted
        used_lore = 0
        for score, rel, e in candidates:
            block = len(e.render())
            if score < 100 and used_lore + block > lore_budget:
                continue          # budget cutoff hits activated entries, never pinned
            picked.setdefault(rel, []).append(e)
            matched_slugs.add(e.slug)
            used_lore += block
            linked_wanted += [s for s in e.links() if s in by_slug]
        # ST-14: one recursion pass — bodies of `recurse: true` entries can trigger
        # further entries (hard depth cap of 1; the extras never recurse again).
        used_lore = self._recursion_pass(
            picked, matched_slugs, by_slug, seed, turn_index,
            recent_texts, player_now, used_lore, lore_budget, haystack)
        if a.follow_links:
            used_lore = self._follow_links(a, picked, by_slug, turn_index, used_lore, lore_budget)
        for rel in self.gated_registries():
            if rel in picked:
                label = rel.replace(".md", "").replace("-", " ").title()
                # "Always in context" has to mean ALWAYS. Priority 1 still
                # competes in the greedy fill, and the smallest-first tie-break
                # pushes a fat lore section to the back of the queue, so at a
                # tight budget a `pinned:` or `critical` entry was dropped whole,
                # silently, while facts and scenes were kept. Split them: the
                # always-on entries go in at priority 0 (the same tier as the
                # premise and the player), the rest keep competing at 2.
                always = [e for e in picked[rel]
                          if e.pinned() or e.weight() == "critical"]
                rest = [e for e in picked[rel] if e not in always]
                if always:
                    sections.append((0, label,
                                     "\n\n".join(e.render() for e in always)))
                if rest:
                    sections.append((2, label + (" (more)" if always else ""),
                                     "\n\n".join(e.render() for e in rest)))
        if a.memories and picked.get("characters.md"):
            # What the people in play remember (D-087), in a section of its own: the same text inside a card would push a
            # pinned card out of a tight budget. Weightiest card first, as picked. A hidden character's are left out: they
            # have not been revealed, and a memory would give them away.
            from . import charmemory
            remembered = charmemory.section(self, picked["characters.md"])
            if remembered:
                sections.append((2, charmemory.SECTION_TITLE, remembered))
        if a.voices and picked.get("characters.md"):
            from . import voices
            talk = voices.section(all_turns, self.entries("characters.md"), picked["characters.md"])
            if talk:
                sections.append((2, voices.SECTION_TITLE, talk))
        if hidden_hits:
            # Hidden entries are diverted here BEFORE the pinned/critical split
            # above, so the "always in context" contract has to be honoured again
            # on this side — a `hidden: true` + `weight: critical` entry (an
            # authored pattern; see wave2_test §1) was dropped whole at tight
            # budgets while its visible sibling survived.
            label = ("Secrets you know (NOT yet revealed to the player — "
                     "foreshadow, hint, let them discover; never state outright)")
            always = [e for e in hidden_hits
                      if e.pinned() or e.weight() == "critical"]
            rest = [e for e in hidden_hits if e not in always]
            if always:
                sections.append((0, label,
                                 "\n\n".join(e.render() for e in always)))
            if rest:
                # The framing has to be repeated, not shared: these two land in
                # different priority tiers and the low one can be cut, so it
                # cannot rely on a header that lives in the other section.
                sections.append((2, (label + " (more)") if always else label,
                                 "\n\n".join(e.render() for e in rest)))

        # related past episodes (Wave 2 hybrid retrieval): folds whose metadata
        # names an entity that just activated, plus their chronological
        # neighbors — old scenes about the people/places now in play.
        all_scenes = self.entries("memory/scenes.md")
        if matched_slugs and len(all_scenes) > scenes_tail:
            tail_slugs = {e.slug for e in all_scenes[-scenes_tail:]}
            wanted: list[int] = []
            for i, sc in enumerate(all_scenes):
                meta = ",".join(sc.attrs.get(k, "") for k in
                                ("characters", "locations", "quests"))
                touched = {templates.slugify(p) for p in meta.split(",")
                           if p.strip()}
                if touched & matched_slugs:
                    wanted += [j for j in (i - 1, i, i + 1)
                               if 0 <= j < len(all_scenes)
                               and all_scenes[j].slug not in tail_slugs]
            if wanted:
                # The LATEST four matches, then sorted back into reading order.
                # Slicing the sorted list took the four LOWEST indices, so this
                # section was permanently anchored to the story's opening: a
                # character who appears in scenes 1-3 and again in 10-12 could
                # only ever be recalled through 1-3, and the longer the story
                # ran the more entrenched that got.
                keep = sorted(sorted(dict.fromkeys(wanted))[-4:])
                sections.append((3, "Related past scenes (entities now present)",
                                 "\n\n".join(all_scenes[j].render()
                                             for j in keep)))

    # --- assemble stage 3: named but not activated -------------------------
    def _resolve_references(self, a: "_Assembly") -> None:
        """Surface what the context already talks about but the lorebook pass
        didn't pull in: [[slug]] references, semantic recall, the canon index."""
        sections, idx, haystack = a.sections, a.idx, a.haystack
        matched_slugs, player = a.matched_slugs, a.player
        # reference resolution: one-liners for [[slug]] referenced anywhere in the
        # gathered context, plus `links:` of activated lore — never hidden ones.
        corpus = haystack + " " + a.scenes + " " + a.arc \
            + " ".join(e.body for e in a.open_threads)
        ref_slugs = a.ref_slugs = [
            s for s in _LINK_RE.findall(corpus) + a.linked_wanted
            if s in idx.entries and s not in matched_slugs and s not in a.followed
            and not idx.entries[s][1].hidden()]
        if ref_slugs:
            lines = [idx.entries[s][1].oneline() for s in dict.fromkeys(ref_slugs)]
            sections.append((3, "Referenced (by name)", "\n".join(lines)))

        # semantic recall (Phase 5, optional): salient entries related to the current
        # context that alias-gating and reference resolution didn't already surface.
        # Full exclude BEFORE the retriever's top-K slice so the K slots go to fresh
        # recalls; hidden entries never surface here (they belong only in Secrets).
        if a.retriever is not None:
            # Hidden entries belong ONLY in the Secrets block, so they must be in
            # the exclude set the retriever sees; the comment above claimed this
            # already happened. Filtering them after the top-K slice instead let
            # them consume the slots: four high-scoring hidden entries with K=4
            # produced no "Recalled" section at all, while eligible ones waited.
            # Scene slugs too. memory/scenes.md is not in INDEX_FILES, but the
            # vector index DOES embed it — and scene rows are recent, long
            # narrative prose, so they are the highest-scoring hits there are.
            # Without them here the whole top-K was spent re-printing episodes
            # already rendered verbatim in "Recent scenes" / "Related past
            # scenes". (The ST-17 pass was fixed for this in round 2; this one
            # was the other half of the same mistake.)
            exclude = (set(matched_slugs) | set(ref_slugs) | a.followed
                       | {e.slug for e in player}
                       | {s for s, (_r, e) in idx.entries.items() if e.hidden()}
                       | {e.slug for e in self.entries("memory/scenes.md")})
            recalled = [e for e in a.retriever(haystack, exclude)
                        if e.slug not in exclude and not e.hidden()]
            if recalled:
                sections.append((3, "Recalled (semantically related)",
                                 "\n\n".join(e.render() for e in recalled)))

        # index of canon events so unreferenced ones stay discoverable by name.
        canon = [e for e in self.entries("canon-events.md") if not e.hidden()]
        if canon:
            names = ", ".join(f"{e.title} [[event:{e.slug}]]" for e in canon)
            sections.append((4, "Known canon events", names))

    # --- assemble stage 4: fit it in the budget ----------------------------
    def _pack_budget(self, a: "_Assembly") -> list[dict]:
        """Fit the gathered sections into the budget, expand macros, and turn
        the result into the message list the model actually receives."""
        sections, budget_tokens = a.sections, a.budget_tokens
        player, clock, seed = a.player, a.clock, a.seed
        # salience budget: keep priority-0 always; fill the rest until budget.
        # No single section may exceed the whole budget, so even an always-on
        # premise/player can't blow past the context window.
        # Ties within a priority are broken SMALLEST-FIRST: the fill is greedy
        # first-fit, so a single fat section used to consume the room several
        # smaller (equally important) ones needed — which made the result
        # non-monotonic, a bigger budget could drop a section a smaller one kept.
        # Order is then restored so the prompt keeps its authored reading order.
        budget = budget_tokens * 4
        used = 0
        kept: list[tuple[int, str]] = []        # (authored position, rendered text)
        ranked = sorted(enumerate(sections),
                        key=lambda it: (it[1][0], len(it[1][2])))
        mark = "\n…(truncated)"
        SEP = 0                 # the "\n\n" join below, counted so we don't overrun
        skipped: list[tuple[int, int, str, str]] = []
        for pos, (pr, title, body) in ranked:
            head = f"## {title}\n"
            seg = head + body
            # Trim against what is LEFT, not against the whole budget. Truncating
            # every section to `budget` and then keeping each priority-0 one
            # unconditionally meant N always-on sections could produce N times the
            # budget: a long premise plus a long player entry measured at 2x.
            # The heading always survives, because a section the model can see the
            # name of is worth more than a few extra characters of its body.
            cost = len(seg) + (SEP if kept else 0)   # "\n\n" between sections
            room = budget - used
            if pr == 0:
                # Always-on. Trim into whatever is left rather than drop it; the
                # heading survives even when nothing else can.
                if cost > room:
                    keep = room - len(head) - len(mark) - (SEP if kept else 0)
                    seg = head + body[:keep] + mark if keep > 0 else f"## {title}"
                    cost = len(seg) + (SEP if kept else 0)
                kept.append((pos, seg))
                used += cost
                continue
            # Everything else: keep it if it fits, otherwise SKIP and carry on —
            # a smaller section further down may still fit, and at a tight budget
            # that is the difference between a degraded prompt and an empty one.
            #
            # This is knowingly not monotone at the margin: there are narrow
            # budget bands where raising the budget promotes a big section and
            # evicts smaller ones that had moved in behind it. Measured at ~5
            # tokens wide. A strict prefix IS monotone, but it lets one fat
            # high-priority section starve every tier below it, which at 220
            # tokens meant no lore reached the model at all. Graceful degradation
            # wins; see docs/DECISIONS.md D-003.
            if cost <= room:
                kept.append((pos, seg))
                used += cost
            else:
                skipped.append((pos, pr, head, body))
        # Whatever room is left goes to ONE trimmed section, best priority first.
        room = budget - used
        for pos, _pr, head, body in sorted(skipped, key=lambda s: s[1]):
            keep = room - len(head) - len(mark) - (SEP if kept else 0)
            if keep > 0:
                kept.append((pos, head + body[:keep] + mark))
            break
        vchosen: list[str] = []
        if a.layout == "cache":
            # D-072: stable first. What changes every turn is set aside for the message that sits between the history and the action:
            # the clock and location, anything built from a clock or random macro, and everything the action itself brings in
            # (the people, places and things it activates, the entries linked to them, related and recalled scenes: rank 2). What
            # stays in the system message is ordered by how often it changes, the authored order breaking ties.
            vol_pos = {p for p, (_pr, ttl, body) in enumerate(sections) if ttl == "Time" or has_volatile_macro(body)}
            rank = lambda k: _stability_rank(sections[k[0]][1], sections[k[0]][0])      # noqa: E731
            main = sorted((k for k in kept if k[0] not in vol_pos and rank(k) < 2), key=lambda k: (rank(k), k[0]))
            chosen = [seg for _pos, seg in main]
            vchosen = [seg for _pos, seg in sorted(k for k in kept if k[0] in vol_pos)]
            vchosen += [seg for _pos, seg in sorted(k for k in kept if k[0] not in vol_pos and rank(k) == 2)]
        else:
            chosen = [seg for _pos, seg in sorted(kept)]

        system = a.writer_rules
        # ST-20: one macro pass over the authored context ({{user}}, {{roll::2d6}}, {{random::a::b}}, {{day}}, {{clock}}). Seeded by
        # (seed, turn) so a retry of the same turn expands identically.
        tm = self.world_state().get("time")
        macro_args = dict(player=(player[0].title if player else "you"), clock=clock,
                          day=(str(tm.get("day", "")) if isinstance(tm, dict) else ""), seed=seed, turn=a.turn_index)
        if chosen:
            ctx = expand_macros("\n\n".join(chosen), **macro_args)
            system += CONTEXT_MARK.rstrip("\n") + "\n\n" + ctx
        if vchosen:
            a.volatile = expand_macros("\n\n".join(vchosen), **macro_args)

        messages = [{"role": "system", "content": system}]
        for t in a.history:
            player = t["role"] == "player"
            # A reply stored with the leftover status label (stories played before D-080) would teach the model to write it
            # again. The transcript itself is left as it is.
            said = t["text"] if player else (drop_status_label(t["text"])[0] or t["text"])
            messages.append({"role": "user" if player else "assistant", "content": said})
        messages.append({"role": "user", "content": a.player_input})
        return messages


class MemoryIndex:
    """In-memory query layer over the story's entries. Rebuilt cheaply each turn;
    Phase 4 will back this with a persisted embeddings index."""

    def __init__(self, store: MemoryStore):
        self.store = store
        self.entries: dict[str, tuple[str, Entry]] = {}
        self.duplicate_slugs: list[str] = []
        for rel in store.index_files():
            for e in store.entries(rel):
                if e.slug in self.entries:
                    self.duplicate_slugs.append(e.slug)
                self.entries[e.slug] = (rel, e)
        corpus = " ".join(e.body for _, e in self.entries.values())
        corpus += " " + store.read("memory/scenes.md") + " " + store.read("memory/arc.md")
        self.ref_counts = Counter(_LINK_RE.findall(corpus))

    def resolve(self, slug: str) -> Entry | None:
        hit = self.entries.get(slug)
        return hit[1] if hit else None

    def relationships(self) -> dict[str, list[tuple[str, str]]]:
        """Derived relationship graph: slug -> [(other_slug, note), ...]."""
        graph = {}
        for slug, (_, e) in self.entries.items():
            rels = e.relationships()
            if rels:
                graph[slug] = rels
        return graph

    def dangling_refs(self) -> list[str]:
        corpus = self.store.read("memory/scenes.md") + " " \
            + self.store.read("memory/arc.md") \
            + " ".join(e.body for _, e in self.entries.values())
        return sorted({s for s in _LINK_RE.findall(corpus) if s not in self.entries})

    def find(self, query: str) -> list[tuple[str, Entry]]:
        q = query.lower().strip()
        scored = []
        for slug, (rel, e) in self.entries.items():
            hay = (e.title + " " + slug + " " + " ".join(e.aliases) + " "
                   + e.body).lower()
            if q in hay:
                # rank: exact trigger match first, then importance + references.
                exact = any(q == t.lower() for t in e.triggers())
                score = (2 if exact else 0) + e.importance + self.ref_counts[slug]
                scored.append((score, rel, e))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [(rel, e) for _, rel, e in scored]


def _masked_render(e: Entry) -> str:
    """A hidden entry seen through a recall tool: name only, framed as an
    unrevealed secret — never the body (the Secrets section in assemble() is
    the one sanctioned channel, with its foreshadow framing)."""
    if not e.hidden():
        return e.render()
    return (f"## {e.title}  {{#{e.slug}}}\n\n(SECRET — known to you but not "
            "yet revealed to the player. Foreshadow only; never state its "
            "details until it is revealed.)")


def trigger_hit(tok: str, haystack: str) -> bool:
    """Word-boundary trigger match against an already-lowercased haystack:
    'Ash' must not activate inside 'washed', nor 'Ana' inside 'banana'."""
    tok = tok.strip().lower()
    if not tok:
        return False
    return re.search(r"(?<!\w)" + re.escape(tok) + r"(?!\w)", haystack) \
        is not None


def _strip_h1(text: str) -> str:
    text = _strip_comments(text).strip()
    lines = text.splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _premise_prose(text: str) -> str:
    """The premise PROSE only: minus the H1 header AND the verbatim `## Opening`
    greeting (which is turn 1 of the transcript, not standing world context — it
    shouldn't also ride in the premise section every turn)."""
    out: list[str] = []
    for ln in _strip_comments(text).splitlines():
        if ln.startswith("# "):
            continue
        if ln.strip().lower().startswith("## opening"):
            break
        out.append(ln)
    return "\n".join(out).strip()


def _recent_paragraphs(text: str, n: int) -> str:
    body = _strip_h1(text)
    if not body:
        return ""
    paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    return "\n\n".join(paras[-n:])


def _unique_slug(root: Path, base: str) -> str:
    # A folder must have a name even when the title slugs to nothing (a
    # title made only of punctuation, or of a script slugify cannot use).
    # templates.slugify used to supply this fallback itself, which is how
    # every unslugabble ENTITY name ended up sharing one key.
    # The fallback has to apply to the SUFFIXED names too. Putting it only on
    # the first assignment meant a second punctuation-only title produced the
    # folder "-2": created on disk and listed by the API, but _guard_slug
    # rejects it (slugify("-2") == "2"), so the save could never be opened —
    # and never deleted either.
    base = templates.slugify_name(base)
    slug, n = base, 2
    while (root / slug).exists():
        slug, n = f"{base}-{n}", n + 1
    return slug


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, FileNotFoundError, OSError):
        return {}


class ScenarioLibrary:
    """Reusable authored worlds under scenarios/. A scenario is the template a save
    is instantiated from (premise + world bible + starting cast + optional rule
    overrides)."""

    def __init__(self, root: str | Path, instructions_dir=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.instructions_dir = Path(instructions_dir) if instructions_dir \
            else None

    def dir(self, slug: str) -> Path:
        return self.root / slug

    def exists(self, slug: str) -> bool:
        return bool(slug) and (self.root / slug / "scenario.json").exists()

    def store(self, slug: str) -> MemoryStore:
        """A MemoryStore over the scenario itself, for authoring its pieces.

        `scenario_dir` is the scenario, so custom lore types declared in its own
        scenario.json resolve. Lived in srv/pieces.py, which meant scenario
        authoring was reachable only over HTTP — the desktop app could edit a
        STORY's lorebook but not the world it is instantiated from.
        """
        if not self.exists(slug):
            raise FileNotFoundError(f"no such scenario: {slug}")
        d = self.dir(slug)
        return MemoryStore(d, None, d)

    def piece_files(self, slug: str) -> list[str]:
        """The piece files a scenario author edits, custom lore types last.

        Includes events.md, which is NOT a lorebook registry — unfired event
        rules must never reach the Writer — but IS authored here.
        """
        store = self.store(slug)
        return SCENARIO_PIECE_FILES + [f for f in store.custom_files()
                                       if f not in SCENARIO_PIECE_FILES]

    def list(self) -> list[dict]:
        out = []
        for d in sorted(self.root.iterdir()):
            if d.is_dir() and (d / "scenario.json").exists():
                data = _read_json(d / "scenario.json")
                out.append({"slug": d.name, "title": data.get("title", d.name),
                            "created": data.get("created", 0),
                            "description": data.get("description", "")})
        out.sort(key=lambda s: s["created"], reverse=True)
        return out

    def create(self, title: str, premise: str, world: str = "",
               description: str = "", introduction: str = "") -> str:
        slug = _unique_slug(self.root, templates.slugify(title))
        templates.seed_scenario(self.root / slug, title, premise, world,
                                description, introduction=introduction,
                                instructions_dir=self.instructions_dir)
        self.identity(slug)          # stamp a stable id for cross-machine imports
        return slug

    def identity(self, slug: str) -> str:
        """Stable id for a world, so an imported save can prove which world it
        actually came from. Slugs are title-derived and therefore collide (any
        two worlds called "Fantasy Adventure"), which let an imported save bind
        to a stranger's world and inherit its rule overrides. Assigned lazily so
        worlds authored before this existed get one on first look."""
        path = self.root / slug / "scenario.json"
        if not path.exists():
            return ""
        data = _read_json(path)
        ident = str(data.get("id", "") or "")
        if not ident:
            ident = uuid.uuid4().hex
            data["id"] = ident
            try:
                path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            except OSError:
                return ""
        return ident

    def update_meta(self, slug: str, title: str = "",
                    description: str | None = None) -> bool:
        """Rename / re-describe a world (the builder's main-details save)."""
        path = self.root / slug / "scenario.json"
        if not path.exists():
            return False
        data = _read_json(path)
        if title.strip():
            data["title"] = title.strip()
        if description is not None:
            data["description"] = str(description).strip()
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return True

    def export(self, slug: str, dest: str | Path) -> str:
        """Zip a scenario's files to `dest` (a .zip path), excluding stray temp
        files — the mirror of SaveLibrary.export. Returns the archive path."""
        src = self.root / slug
        if not (src / "scenario.json").exists():
            raise FileNotFoundError(f"no such scenario: {slug}")
        dest = Path(dest)
        if dest.suffix.lower() != ".zip":
            dest = dest.with_suffix(".zip")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(src.rglob("*")):
                if p.is_dir() or p.name.endswith((".tmp", *DERIVED_DB_SUFFIXES)):
                    continue
                z.write(p, p.relative_to(src).as_posix())
        return str(dest)

    def import_(self, zip_path: str | Path, title: str | None = None) -> str:
        """Load a world exported by export() into a new scenario folder. Mirror of
        SaveLibrary.import_, keyed on scenario.json. Returns the new slug."""
        zip_path = Path(zip_path)
        base_title = title or zip_path.stem
        with zipfile.ZipFile(zip_path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            marks = [n for n in names if n.rsplit("/", 1)[-1] == "scenario.json"]
            if not marks:
                raise ValueError(
                    "archive has no scenario.json — not a Coderain world export")
            mark = min(marks, key=lambda n: n.count("/"))
            prefix = mark[:-len("scenario.json")]          # "" or "inner/"
            slug = _unique_slug(self.root, templates.slugify(base_title))
            dst = self.root / slug
            dst.mkdir(parents=True)
            for n in names:
                if prefix and not n.startswith(prefix):
                    continue
                rel = n[len(prefix):]
                if not _safe_zip_member(dst, rel):     # guard traversal + absolute
                    continue
                target = dst / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(n) as srcf, open(target, "wb") as outf:
                    shutil.copyfileobj(srcf, outf)
        if title:
            self.rename(slug, title)
        return slug

    def rename(self, slug: str, title: str) -> bool:
        p = self.root / slug / "scenario.json"
        if not p.exists():
            return False
        data = _read_json(p)
        data["title"] = title
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return True

    def delete(self, slug: str) -> bool:
        if not _safe_child(self.root, slug):    # never rmtree outside the root
            return False
        d = self.root / slug
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            return True
        return False

    def ensure_default(self) -> None:
        """Seed the bundled showcase world on a fresh install. Only when the
        library is empty, so a user who deletes it isn't force-fed it again."""
        if not self.list():
            from . import default_scenario
            default_scenario.seed(self.root / default_scenario.SLUG)


class SaveLibrary:
    """Playthroughs under saves/. Each save is instantiated from a scenario (its
    authored world is copied in) and then evolves independently; rule files are
    inherited live from the scenario / global instructions unless overridden."""

    def __init__(self, root: str | Path, scenarios: ScenarioLibrary,
                 instructions_dir: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.scenarios = scenarios
        self.instructions_dir = Path(instructions_dir)

    def dir(self, slug: str) -> Path:
        return self.root / slug

    def meta(self, slug: str) -> dict:
        return _read_json(self.root / slug / "meta.json")

    def _write_meta(self, slug: str, meta: dict) -> None:
        (self.root / slug / "meta.json").write_text(
            json.dumps(meta, indent=2), encoding="utf-8")

    def list(self) -> list[dict]:
        out = []
        for d in sorted(self.root.iterdir()):
            if d.is_dir() and (d / "meta.json").exists():
                data = _read_json(d / "meta.json")
                out.append({"slug": d.name, "title": data.get("title", d.name),
                            "created": data.get("created", 0),
                            "updated": data.get("updated", data.get("created", 0)),
                            "scenario": data.get("scenario", ""),
                            "mode": data.get("mode", "")})
        out.sort(key=lambda s: s["updated"], reverse=True)
        return out

    def create(self, title: str, scenario_slug: str = "",
               rpg_enabled: bool = False, premise: str = "",
               mode: str = "", rpg_cfg: dict | None = None,
               start_time: dict | None = None) -> str:
        """Create a save. From a scenario (its world is copied in) or, when no
        scenario is given, directly from an inline `premise` (no scenario is
        registered — avoids scenario proliferation for one-off stories).
        `mode` = 'simple' | 'rpg' (Wave 3); 'rpg' also enables mechanics."""
        if mode == "rpg":
            rpg_enabled = True
        slug = _unique_slug(self.root, templates.slugify(title))
        scen_dir = (self.scenarios.dir(scenario_slug)
                    if self.scenarios.exists(scenario_slug) else None)
        if scen_dir is not None:
            # Ensure the world has an id before new_save records it in the save.
            self.scenarios.identity(scenario_slug)
        templates.new_save(self.root / slug, scen_dir, title,
                           scenario_slug if scen_dir else "", rpg_enabled,
                           premise=premise, mode=mode, rpg_cfg=rpg_cfg,
                           instructions_dir=self.instructions_dir,
                           start_time=start_time)
        # Genesis record: proves the event log reaches back to the save's very
        # beginning, so a branch may rebuild state from scratch by replay. A
        # save without it (pre-sweep) can't be told apart from one that lost
        # records — those branches keep their state and warn instead.
        store = MemoryStore(self.root / slug, self.instructions_dir, scen_dir)
        store.append_event_log({"turn": 0, "env": {}})
        return slug

    def exists(self, slug: str) -> bool:
        """Mirror of ScenarioLibrary.exists — a save is real if it has meta.json."""
        return bool(slug) and (self.root / slug / "meta.json").exists()

    def store(self, slug: str) -> MemoryStore:
        # A missing save must RAISE, not materialize: the migration below
        # seeds play files, so opening a bad slug used to conjure a phantom
        # save folder (found via a literal saves/undefined directory).
        if not (self.root / slug / "meta.json").exists():
            raise FileNotFoundError(f"no such save: {slug}")
        scen = self.meta(slug).get("scenario", "")
        scen_dir = self.scenarios.dir(scen) if self.scenarios.exists(scen) else None
        store = MemoryStore(self.root / slug, self.instructions_dir, scen_dir)
        # Migration: seed any file this save predates (e.g. timeline.md, or
        # events.md/threads.md on saves older than those features). Covers world
        # files too — reseeding only PLAY_FILES left older saves with a missing
        # events.md forever, so event_rules() silently yielded nothing and the
        # editor showed a blank pane with no skeleton. Idempotent: existence-
        # guarded, so it only writes what is actually absent.
        for rel in list(templates.PLAY_FILES) + list(templates.SCENARIO_FILES):
            if store.path(rel).exists():
                continue
            if rel in templates.USER_DEFAULTABLE:
                store.write(rel, templates.user_default(rel, self.instructions_dir))
            elif rel in templates.FILE_SKELETONS:
                store.write(rel, templates.FILE_SKELETONS[rel])
        # Wave 2: custom lore files declared by the scenario materialize in the
        # save on first open (copied from the scenario when authored there).
        for name in store.custom_files():
            if not store.path(name).exists():
                src = (scen_dir / name) if scen_dir else None
                if src is not None and src.exists():
                    store.write(name, src.read_text(encoding="utf-8"))
                else:
                    label = name.removesuffix(".md").replace("-", " ").title()
                    store.write(name, f"# {label}\n\n{label} — custom lore registry.\n")
        # Rule overrides forked from a shipped default follow the app forward;
        # a genuinely edited override is preserved untouched.
        for rel in RULE_FILES:
            templates.upgrade_rule_override(self.root / slug / rel)
            if scen_dir is not None:
                templates.upgrade_rule_override(scen_dir / rel)
        _sync_player_stats(store)
        return store

    def touch(self, slug: str) -> None:
        """Bump the save's updated timestamp (so recency sort reflects play)."""
        meta = self.meta(slug)
        if meta:
            meta["updated"] = time.time()
            self._write_meta(slug, meta)

    def branch(self, slug: str, turn_n: int,
               rpg_cfg: dict | None = None) -> tuple[str, list[str]]:
        """Fork a save at turn N (SPEC-V2 §4.2): copy the save, truncate the
        transcript to N, restore the Markdown memory from the nearest pre-fold
        snapshot ≤ N (avoiding "remembers the future" bleed), then rebuild the
        state by replaying the events log up to N (rolls are deterministic).
        Past snapshot retention the branch still works but keeps the current
        memory files — returned warnings say so. Returns (new_slug, warnings)."""
        from . import validator as validator_mod
        src = self.root / slug
        if not (src / "meta.json").exists():
            raise FileNotFoundError(f"no such save: {slug}")
        src_store = self.store(slug)
        turns = src_store.turns()
        turn_n = max(1, min(int(turn_n), len(turns)))
        warnings: list[str] = []
        title = f"(BRANCH) {src_store.title} @T{turn_n}"
        dst_slug = _unique_slug(self.root, templates.slugify(title))
        dst = self.root / dst_slug
        shutil.copytree(src, dst,
                        ignore=shutil.ignore_patterns(".snapshots", "*.tmp",
                                                      *DERIVED_DB_PATTERNS))
        meta = _read_json(dst / "meta.json")
        meta.update({"title": title, "created": time.time(),
                     "updated": time.time()})
        (dst / "meta.json").write_text(json.dumps(meta, indent=2),
                                       encoding="utf-8")
        scen = meta.get("scenario", "")
        scen_dir = self.scenarios.dir(scen) if self.scenarios.exists(scen) \
            else None
        dst_store = MemoryStore(dst, self.instructions_dir, scen_dir)

        # 1) memory fidelity: nearest pre-fold snapshot with <= N turns.
        snap = _nearest_snapshot(src, turn_n)
        snap_turns = 0
        if snap is not None:
            for f in snap.rglob("*"):
                if f.is_file():
                    rel = f.relative_to(snap)
                    target = dst / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, target)
            snap_turns = len(MemoryStore(snap).turns())
        else:
            warnings.append(
                "no snapshot old enough — memory files (characters, scenes, "
                "arc) may contain post-branch knowledge")

        # the author's changes are corrections, not story: the branch keeps the latest ones, whatever the snapshot held (D-089)
        from . import retcon
        if (src / retcon.FILE).exists():
            (dst / retcon.FILE).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / retcon.FILE, dst / retcon.FILE)

        # 2) transcript: exactly turns 1..N (verbatim, from the source).
        dst_store.write("transcript.md", templates.FILE_SKELETONS["transcript.md"])
        for t in turns[:turn_n]:
            dst_store.append_turn(t["role"], t["text"])

        # 3) state: replay the events log onto the restored base.
        records = _read_event_log(src_store)
        # A log is "complete" when it reaches back to the save's beginning: a
        # genesis record (turn 0, seeded at creation) or a first-exchange
        # record (opening logs turn 1, first exchange turn 2). Only then can
        # the state be rebuilt from scratch without a snapshot.
        complete = bool(records) and records[0].get("turn", 99) <= 2
        replay = True
        if snap is None:
            if complete:
                # No snapshot but a complete log: rebuild state from a fresh
                # block, preserving identity (seed keeps rolls deterministic).
                cur = dst_store.rpg_state()
                cur_full = dst_store.world_state()   # copied-from-source full state
                state = templates.initial_state(rpg_cfg)
                state["rpg"]["enabled"] = bool(cur.get("enabled"))
                state["rpg"]["seed"] = cur.get("seed", state["rpg"]["seed"])
                if isinstance(cur.get("player", {}).get("stats"), dict):
                    state["rpg"]["player"]["stats"] = dict(cur["player"]["stats"])
                # Carry forward top-level state that NO event delta can rebuild
                # (author's note, quick actions, output-regex rules) — else a
                # branch before the first fold silently loses them.
                for k in ("authors_note", "quick_actions", "regex_rules", "response_length"):
                    if k in cur_full:
                        state[k] = cur_full[k]
                dst_store.set_world_state(state)
                snap_turns = 0
            else:
                # Replaying onto the source's CURRENT state would double-apply
                # every delta — keep the state as-is and say so loudly.
                replay = False
                warnings.append(
                    "event log doesn't reach the save's beginning — state kept "
                    f"as of the original save's latest turn, not T{turn_n}")
        if replay:
            replayable = [r for r in records
                          if snap_turns < r.get("turn", 0) <= turn_n]
            validator_mod.replay_records(dst_store, rpg_cfg or {}, replayable)
        # the branch's own log = everything up to the fork
        _write_event_log(dst_store,
                         [r for r in records if r.get("turn", 0) <= turn_n])
        # fate's cache (memory/fate.jsonl) was copied with the save: keep only the exchanges the branch has (D-045)
        from . import fate as fate_mod
        fate_mod.prune(dst_store, turn_n)

        # 4) drop folds/timeline lines that cover post-branch turns, then make
        # the fold counter agree with the scenes that actually remain — a
        # future-counting .fold_state.json would leave turns never folded.
        uncovered = _filter_folds_after(dst_store, turn_n)
        _reconcile_fold_state(dst_store, uncovered)
        _forget_unfolded_memories(dst_store)
        return dst_slug, warnings

    def duplicate(self, slug: str, new_title: str | None = None) -> str:
        src = self.root / slug
        if not (src / "meta.json").exists():
            raise FileNotFoundError(f"no such save: {slug}")
        title = new_title or (self.meta(slug).get("title", slug) + " (copy)")
        dst_slug = _unique_slug(self.root, templates.slugify(title))
        # A branch starts clean: don't drag along the original's undo history or a
        # stray half-written temp file.
        shutil.copytree(src, self.root / dst_slug,
                        ignore=shutil.ignore_patterns(".snapshots", "*.tmp", *DERIVED_DB_PATTERNS))
        meta = self.meta(dst_slug)
        meta.update({"title": title, "created": time.time(), "updated": time.time()})
        self._write_meta(dst_slug, meta)
        return dst_slug

    def rename(self, slug: str, title: str) -> bool:
        meta = self.meta(slug)
        if not meta:
            return False
        meta["title"] = title
        meta["updated"] = time.time()
        self._write_meta(slug, meta)
        return True

    def delete(self, slug: str) -> bool:
        if not _safe_child(self.root, slug):    # never rmtree outside the root
            return False
        d = self.root / slug
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            return True
        return False

    def export(self, slug: str, dest: str | Path) -> str:
        """Zip a save's live files to `dest` (a .zip path), excluding the undo
        snapshot history and any stray temp files. Returns the archive path."""
        src = self.root / slug
        if not (src / "meta.json").exists():
            raise FileNotFoundError(f"no such save: {slug}")
        dest = Path(dest)
        if dest.suffix.lower() != ".zip":
            dest = dest.with_suffix(".zip")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(src.rglob("*")):
                if p.is_dir():
                    continue
                rel = p.relative_to(src)
                # canon/ is the shadow ledger: derived from the transcript, rebuilt
                # on demand, and not part of the story, so it does not travel.
                if (".snapshots" in rel.parts or "canon" in rel.parts
                        or p.name.endswith((".tmp", *DERIVED_DB_SUFFIXES))):
                    continue
                z.write(p, rel.as_posix())
        return str(dest)

    def import_(self, zip_path: str | Path, title: str | None = None) -> str:
        """Load a save exported by export() into a new save folder. Validates that
        the archive is actually a save (has a meta.json), tolerates a save nested one
        level deep, and never cross-moves files (so duplicate names can't clobber).
        Returns the new save's slug."""
        zip_path = Path(zip_path)
        base_title = title or zip_path.stem
        with zipfile.ZipFile(zip_path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
            metas = [n for n in names if n.rsplit("/", 1)[-1] == "meta.json"]
            if not metas:
                raise ValueError(
                    "archive has no meta.json — not a Coderain save export")
            # The save root = the folder holding the shallowest meta.json.
            meta_name = min(metas, key=lambda n: n.count("/"))
            prefix = meta_name[:-len("meta.json")]        # "" or "inner/"
            slug = _unique_slug(self.root, templates.slugify(base_title))
            dst = self.root / slug
            dst.mkdir(parents=True)
            for n in names:
                if prefix and not n.startswith(prefix):
                    continue                              # ignore files outside the save
                rel = n[len(prefix):]
                if not _safe_zip_member(dst, rel):        # guard traversal + absolute
                    continue
                target = dst / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(n) as srcf, open(target, "wb") as outf:
                    shutil.copyfileobj(srcf, outf)
        meta = self.meta(slug)
        meta.setdefault("created", time.time())
        meta["title"] = title or meta.get("title", base_title)
        meta["updated"] = time.time()
        # Only keep the link to a local world when it is provably the SAME world.
        # Slugs are title-derived, so an imported save could otherwise bind to an
        # unrelated local world with a colliding slug and silently inherit its
        # rule overrides and lore-type declarations. Unlinking is safe: a save
        # carries its own copy of the world, so it stays fully playable.
        scen = str(meta.get("scenario", "") or "")
        if scen and self.scenarios.exists(scen):
            local_id = self.scenarios.identity(scen)
            if str(meta.get("scenario_id", "") or "") != local_id:
                meta["scenario"] = ""
                meta["scenario_unlinked"] = scen
        self._write_meta(slug, meta)
        return slug


def _nearest_snapshot(save_dir: Path, turn_n: int) -> Path | None:
    """The most recent pre-fold snapshot whose transcript has <= turn_n turns —
    the memory base a branch at turn_n restores from."""
    snaps = save_dir / ".snapshots"
    if not snaps.exists():
        return None
    best: tuple[int, Path] | None = None
    # Timestamp dirs only: the per-reason pools (.snapshots/refold/) are their
    # own retention space and are not branch restore points.
    for d in sorted(p for p in snaps.iterdir()
                    if p.is_dir() and _SNAP_NAME_RE.fullmatch(p.name)):
        try:
            count = len(MemoryStore(d).turns())
        except Exception:  # noqa: BLE001 — a corrupt snapshot never blocks
            continue
        if count <= turn_n and (best is None or count >= best[0]):
            best = (count, d)
    return best[1] if best else None


def _read_event_log(store: MemoryStore) -> list[dict]:
    out = []
    for line in store.read("memory/events.jsonl").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _write_event_log(store: MemoryStore, records: list[dict]) -> None:
    store.write("memory/events.jsonl",
                "".join(json.dumps(r, ensure_ascii=False) + "\n"
                        for r in records))


def _fold_range(attr: str) -> tuple[int, int]:
    """The (start, end) source turns of a fold's `turns:` attr — 'a-b' or a bare
    'n'. (0, 0) when it is missing or unparseable."""
    m = re.match(r"\s*(\d+)(?:\s*-\s*(\d+))?", attr or "")
    if not m:
        return 0, 0
    start = int(m.group(1))
    return start, int(m.group(2) or start)


def _fold_end(attr: str) -> int:
    """The end turn of a fold's `turns:` attr — 'a-b' or a bare 'n'."""
    return _fold_range(attr)[1]


def _filter_folds_after(store: MemoryStore, turn_n: int) -> int | None:
    """Remove scenes + timeline lines whose source-turn range reaches past the
    branch point (they summarize turns the branch no longer has).

    Returns the EARLIEST source turn left uncovered by those removals, or None if
    nothing was removed. A scene covering turns 40-50 dropped at branch point 45
    leaves 40-45 summarized by nothing, and the fold pointer must be told: see
    _reconcile_fold_state, which otherwise trusts a counter this just made
    stale."""
    scenes = store.entries("memory/scenes.md")
    uncovered = None
    for sc in scenes:
        start, end = _fold_range(sc.attrs.get("turns", ""))
        if end > turn_n:
            store.remove_entry("memory/scenes.md", sc.slug)
            if start > 0:
                uncovered = start if uncovered is None else min(uncovered, start)
    kept = []
    for ln in store.read("memory/timeline.md").splitlines():
        tm = _TL_RANGE_RE.search(ln)
        if tm and int(tm.group(2)) > turn_n:
            continue
        kept.append(ln)
    store.write("memory/timeline.md", "\n".join(kept).rstrip("\n") + "\n")
    return uncovered


def _reconcile_fold_state(store: MemoryStore,
                          uncovered_from: int | None = None) -> None:
    """Recompute .fold_state.json from the scenes actually present. After a
    branch restores an older snapshot (which may predate the fold counter) or
    filters folds away, an inherited counter would claim turns were folded
    that no scene covers — those turns would silently never fold again."""
    scenes = store.entries("memory/scenes.md")
    folded = 0
    unreadable = False
    for sc in scenes:
        end = _fold_end(sc.attrs.get("turns", ""))
        # A scene with no parseable `turns:` is not evidence that those turns are
        # unfolded — it is evidence of nothing. Counting it as 0 rewound the
        # pointer and re-folded turns already folded: duplicate scenes, duplicate
        # [T..] timeline lines so recall resolves ambiguously, and old promotions
        # re-applied with rewrite=True over entities corrected since. Reachable on
        # a pre-Wave-2 save, a hand-edit (scenes.md is editable), or a rangeless
        # scene. Keep the existing pointer for those.
        if end <= 0:
            unreadable = True
        folded = max(folded, end)
    st = store.state()
    # Never claim more turns are folded than the transcript still has: a pointer
    # past the end means the turns that replace the dropped ones fall inside the
    # "already folded" region and are never summarized at all.
    # CLAMP DOWN ONLY, never recompute upward or downward from the scenes alone.
    # A scene whose `turns:` attr is missing or unparseable (a pre-Wave-2 save, a
    # hand-edit — memory/scenes.md is an editable file — or the rangeless kind
    # refold refuses) contributes 0, and rewinding the pointer to that re-folds
    # turns that were already folded: duplicate scenes, duplicate [T..] timeline
    # lines so recall resolves ambiguously, and old promotions re-applied with
    # rewrite=True over entities that have since been corrected.
    try:
        prior_turns = int(st.get("folded_turns", 0) or 0)
    except (TypeError, ValueError):
        prior_turns = 0
    cap = len(store.turns())
    # `uncovered_from` is the first turn a just-removed scene used to summarize.
    # Trusting the prior pointer past that point was the hole: a branch that
    # drops the scene covering turns 40-50 at branch point 45 leaves 40-45
    # summarized by nothing, and a prior pointer of 50 clamped only to `cap`
    # still claimed 45 — so those six turns were never folded by anyone.
    if unreadable:
        trusted = min(prior_turns, cap)
        if uncovered_from is not None:
            trusted = min(trusted, uncovered_from - 1)
        folded = max(folded, max(0, trusted))
    st["folded_turns"] = min(folded, cap)
    # `folded_scenes` counts scenes already folded INTO THE ARC, and nothing here
    # is evidence of that — arc.md may cover only the first few. Assuming all of
    # them (the old `len(scenes)`) put every remaining scene in the arc's blind
    # spot: never arc-folded, and gone from context once past `scenes_tail`.
    try:
        prior = int(st.get("folded_scenes", 0) or 0)
    except (TypeError, ValueError):
        prior = 0
    st["folded_scenes"] = max(0, min(prior, len(scenes)))
    if "memory_ranges" in st:                    # turns no fold covers any more are read for memories again (D-087)
        from . import charmemory
        st["memory_ranges"] = charmemory.clip_ranges(st["memory_ranges"], st["folded_turns"])
    store.write_state(st)


def _forget_unfolded_memories(store: MemoryStore) -> None:
    """Characters' memories come only from folds, so one from turns no fold covers any more (a branch, an undo past a fold) goes,
    and is collected again when those turns fold again (D-087). By the fold pointer, not the branch point: a restored older
    snapshot may fold turns again that a copied memory file already covered."""
    from . import charmemory
    try:
        folded = int(store.state().get("folded_turns", 0) or 0)
    except (TypeError, ValueError):
        folded = 0
    charmemory.forget_after(store, folded)


def _sync_player_stats(store: MemoryStore) -> None:
    """Keep the player's attribute BASELINES visible + authoritative in player.md.

    Markdown is the source of truth for authored numbers: a `stats:` line on the
    player entry overwrites the matching baselines in state.json's rpg block on
    every open (edit the file → the sheet follows). If player.md has no stats line
    yet but the rpg block does, the current numbers are written INTO player.md once
    so they stop being json-only. Mutables (hp/mana/xp/level/conditions) never sync
    — they live in state.json alone. NOTE: nothing in rpg.apply mutates attribute
    baselines today; if a stat-increase mechanic is ever added it must write the new
    value back to player.md (md wins here on every open). Best-effort: a malformed
    file never blocks opening a save."""
    try:
        rpg = store.rpg_state()
        p_stats = rpg.get("player", {}).get("stats")
        if not isinstance(p_stats, dict):
            return
        players = store.entries("player.md")
        player = next((e for e in players if e.slug == "player"),
                      players[0] if players else None)
        if player is None:
            return
        changed_state = False
        changed_md = False
        md_stats = player.stats()
        if md_stats:
            merged = {**p_stats, **md_stats}      # md wins for the stats it lists
            if merged != p_stats:
                rpg["player"]["stats"] = merged
                changed_state = True
        elif p_stats:
            player.attrs["stats"] = ", ".join(f"{k} {v}" for k, v in p_stats.items())
            changed_md = True
        # Wave 3: abilities/titles follow the same pattern — the md line wins in
        # full when present; a json-only list is written INTO player.md once.
        # (Grants also write back to md at apply time, so this is the safety net.)
        for key in ("abilities", "titles"):
            md_line = player.attrs.get(key, "").strip()
            json_list = rpg.get("player", {}).get(key)
            if md_line:
                parsed = [p.strip() for p in md_line.split(",") if p.strip()]
                if parsed != (json_list or []):
                    rpg["player"][key] = parsed
                    changed_state = True
            elif isinstance(json_list, list) and json_list:
                player.attrs[key] = ", ".join(json_list)
                changed_md = True
        if changed_state:
            store.set_rpg_state(rpg)
        if changed_md:
            store.upsert_entry("player.md", player)
    except Exception:  # noqa: BLE001
        pass


class Library:
    """Top-level app storage: global instructions + scenarios + saves under one root.
    Wires the three layers together and seeds the global rule masters on first use."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.instructions_dir = self.root / "instructions"
        # Seed + migrate the global rule masters. `outdated_rules` = user-edited
        # masters that now differ from the shipped default (an update was withheld to
        # protect the edit); the UI/CLI can offer a reset. Unedited masters are
        # upgraded automatically so app updates actually reach installed rules.
        self.outdated_rules = templates.seed_instructions(self.instructions_dir)
        self.scenarios = ScenarioLibrary(self.root / "scenarios",
                                         self.instructions_dir)
        self.saves = SaveLibrary(self.root / "saves", self.scenarios,
                                 self.instructions_dir)

    def reset_all_rules(self) -> list[str]:
        """Force-restore every global master to its current shipped default (the
        nuclear 'reset rules to default' action). Save/scenario overrides are left
        alone. Returns the files reset and refreshes the version ledger."""
        for name in templates.RULE_FILES:
            (self.instructions_dir / name).write_text(
                templates.default_rule(name), encoding="utf-8")
        self.outdated_rules = templates.seed_instructions(self.instructions_dir)
        return list(templates.RULE_FILES)

    # --- convenience / backward-compatible helpers ---
    def create_story(self, title: str, premise: str) -> str:
        """Simple 'new story from a premise' flow (+ tests): create a save directly
        from the inline premise. Does NOT register a scenario — one-off stories must
        not litter the reusable-world library (author a scenario explicitly for
        reuse)."""
        return self.saves.create(title, premise=premise)

    def list_stories(self) -> list[dict]:
        return self.saves.list()

    def store(self, slug: str) -> MemoryStore:
        return self.saves.store(slug)

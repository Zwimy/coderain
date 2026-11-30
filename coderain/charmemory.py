"""What each character remembers (D-087): who hurt, betrayed, helped, saved or loved them, what was promised, what they lost,
what else happened to them, including what the player did.

Where it lives. `memory/character-memories.md` in the save, one `## Name {#slug}` section per character, one "- " line per
memory. It is NOT written into the character's card: a fold hands the card to the model and keeps what it writes back, so
anything kept there would be rewritten, dropped or reworded over time, and a card's text also sets off other lore and is read
for looks. The editor shows the memories as part of the card, and the writer gets them beside it.

Who writes it. The scene fold proposes memories ("memories" in its JSON) and `collect` checks every one: the one who remembers
is a character on file and is named in those turns, so is the other person when it is a character, the text is one bounded
line, a near-copy of one already kept is refused, and there is a cap per fold and per character. A line the app collected
carries the turns it came from ("[T7-12]"); a line without that tag is the author's, is never dropped to make room, and
survives branching and undo.

What the writer sees. For the characters whose cards are in play, a short list per character (the most important and the
newest, in the order they happened), in a section of its own so memories can never push a card out of the prompt.
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass

from .memory import _HEADING_RE, _real_headings, _unhide, _ZW, Entry, name_key, split_honorific, trigger_hit
from .templates import FILE_SKELETONS, slugify

FILE = "memory/character-memories.md"
# What kind of thing a memory is. A label for the page and for choosing which to show; the sentence says who did what.
KINDS = ("hurt", "betrayed", "helped", "loved", "promised", "lost", "happened")
TEXT_LIMIT = 200          # characters in one memory (a fold's other one-line values use the same bound)
PER_FOLD = 8              # accepted from one fold, the weightiest first
RAW_PER_FOLD = 32         # items read from the model's list at all (summarizer.LIST_LIMIT)
PER_CHARACTER = 40        # kept per character; the least weighty and oldest collected line goes first
SHOWN = 6                 # shown to the writer per character
SHOWN_CHARS = 900         # and this many characters of them at most
SECTION_CHARS = 3000      # for all characters in play together
SECTION_TITLE = "What the people here remember (it shapes how they treat others; they do not recite it)"

_LINE_RE = re.compile(r"^\[T(\d+)(?:\s*-\s*(\d+))?\]\s+([a-z]+)(?:\s*,\s*([a-z0-9-]+))?\s*,\s*([1-5])/5\s*:\s*(.+)$")
_FILLER = frozenset({"the", "a", "an", "to", "of", "and", "in", "on", "at", "by", "with", "for", "from", "his", "her", "their",
                     "its", "was", "is", "had", "has", "that", "this"})
_PLAYER = "player"
# Links in a memory: "[[hollis-wren]]", "[[char:hollis-wren]]" and "[[Hollis Wren]]". Wider than the engine's own link
# pattern, which takes no spaces: the model brackets whole names too, and D-095's blind check found memories keeping them.
_MEMORY_LINK_RE = re.compile(r"\[\[(?:[a-z-]+:)?\s*([^\[\]\n]+?)\s*\]\]")
# What only the player saw is the player's own: the one watched may never know it. D-095 found "The player witnessed Ulf
# Harker steal..." given to Ulf. "watched over", "watched after" and "watched out for" are care, so they are not watching.
_WATCHED = (r"(?:\s+(?:had|has|have|\w+ly)){0,3}\s+(?:witness(?:es|ed)?|watch(?:es|ed)?(?!\s+(?:over|after|out)\b)"
            r"|overh(?:ears?|eard))\b")
_SEEN_BY = r"\b(?:witnessed|watched|overheard|seen)\s+by\s+(?:the\s+)?"


@dataclass(frozen=True)
class Memory:
    text: str
    kind: str = ""        # "" for a line the author wrote
    other: str = ""       # the other person's slug, "player", or ""
    weight: int = 5
    start: int = 0        # the turns it was collected from (1-based); 0 for the author's own line
    end: int = 0

    @property
    def by_hand(self) -> bool:
        return not self.end

    def line(self) -> str:
        """As it is stored and shown in the editor, without the "- "."""
        if self.by_hand:
            return self.text
        turns = f"T{self.start}-{self.end}" if self.start != self.end else f"T{self.end}"
        who = f", {self.other}" if self.other else ""
        return f"[{turns}] {self.kind}{who}, {self.weight}/5: {self.text}"


@dataclass
class Sheet:
    title: str
    memories: list[Memory]
    notes: list[str]      # anything else the author put in the section: kept as it is, never shown to the writer


def _one_line(v, limit: int = TEXT_LIMIT) -> str:
    text = " ".join(str(v or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return (cut[:cut.rfind(" ")] if " " in cut[limit // 2:] else cut).rstrip(" ,;:") + "..."


def parse_line(raw: str) -> Memory | None:
    """One memory line, with or without its "- ". A line that does not carry a well-formed tag is the author's own, kept whole."""
    text = " ".join(str(raw or "").split())
    if text.startswith("- "):
        text = text[2:].strip()
    if not text or text == "-":
        return None
    m = _LINE_RE.match(text)
    if not m or m.group(3) not in KINDS:
        return Memory(text=text[:TEXT_LIMIT * 2])
    start = int(m.group(1))
    end = int(m.group(2) or start)
    if start < 1 or end < start:
        return Memory(text=text[:TEXT_LIMIT * 2])
    return Memory(text=m.group(6).strip()[:TEXT_LIMIT * 2], kind=m.group(3), other=m.group(4) or "", weight=int(m.group(5)),
                  start=start, end=end)


# --- the file -------------------------------------------------------------------------------------------------------------

def _text(store) -> str:
    """The file with every "<!--" taken as plain text. Elsewhere an unterminated one hides the rest of a file, so one typed
    into a memory would hide every section after it, and the next write would fold their lines into this one."""
    return store.read(FILE).replace("<!--", "<" + _ZW + "!--")


def load(store) -> dict[str, Sheet]:
    """{slug: Sheet} in file order. A repeated slug's lines are read together."""
    text = _text(store)
    lines = text.splitlines()
    heads = _real_headings(text)
    out: dict[str, Sheet] = {}
    for n, (at, slug) in enumerate(heads):
        stop = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
        m = _HEADING_RE.match(lines[at])
        title = _unhide(m.group(1).strip()) if m else slug
        sheet = out.setdefault(slug, Sheet(title, [], []))
        for raw in lines[at + 1:stop]:
            line = _unhide(raw).strip()
            if line.startswith("- ") or line == "-":
                memory = parse_line(line)
                if memory:
                    sheet.memories.append(memory)
            elif line:
                sheet.notes.append(line)
    return out


def memories_of(store, slug: str) -> list[Memory]:
    sheet = load(store).get(slug)
    return sheet.memories if sheet else []


def _safe(s: str) -> str:
    # Same neutralizing as Entry.render: an unterminated "<!--" would hide every section after it.
    return " ".join(str(s).split()).replace("<!--", "<" + _ZW + "!--")


def _render(slug: str, sheet: Sheet) -> list[str]:
    body = [f"- {_safe(m.line())}" for m in sheet.memories]
    notes = [_safe(n) for n in sheet.notes]         # none is a "## " heading: that would have started a section
    return [f"## {_safe(sheet.title) or slug}  {{#{slug}}}", "", *notes, *body, ""]


def save_sheets(store, changes: dict[str, Sheet | None]) -> None:
    """Write these sections (None, or an empty sheet, removes one) and leave every other line of the file as it is."""
    if not changes:
        return
    text = _text(store) or FILE_SKELETONS[FILE]
    for slug, sheet in changes.items():
        lines = text.splitlines()
        heads = _real_headings(text)
        mine = [n for n, (_at, s) in enumerate(heads) if s == slug]
        covered: set[int] = set()
        for n in mine:
            stop = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
            covered.update(range(heads[n][0], stop))
        block = _render(slug, sheet) if sheet and (sheet.memories or sheet.notes) else []
        if not mine:
            if block:
                text = text.rstrip("\n") + "\n\n" + "\n".join(block).rstrip("\n") + "\n"
            continue
        first = heads[mine[0]][0]
        out: list[str] = []
        for i, line in enumerate(lines):
            if i == first:
                out.extend(block)
            if i not in covered:
                out.append(line)
        text = "\n".join(out).rstrip("\n") + "\n"
    store.write(FILE, text)


# --- adding, checking, trimming ------------------------------------------------------------------------------------------

def _words(text: str) -> frozenset:
    return frozenset(w for w in name_key(text).split() if w not in _FILLER)


def same_memory(a: Memory, b: Memory) -> bool:
    """The same thing said again, nearly word for word. A different person or a clearly different sentence is a new memory."""
    if a.other and b.other and a.other != b.other:
        return False
    x, y = _words(a.text), _words(b.text)
    if not x or not y:
        return name_key(a.text) == name_key(b.text)
    return len(x & y) / len(x | y) >= 0.8


def trim(memories: list[Memory]) -> tuple[list[Memory], list[Memory]]:
    """(kept, let go) at PER_CHARACTER. The author's lines are never let go; among collected ones the least weighty goes
    first, and of equal weight the oldest."""
    over = len(memories) - PER_CHARACTER
    if over <= 0:
        return memories, []
    ranked = sorted((i for i, m in enumerate(memories) if not m.by_hand), key=lambda i: (memories[i].weight, memories[i].end, i))
    gone = set(ranked[:over])
    return [m for i, m in enumerate(memories) if i not in gone], [memories[i] for i in sorted(gone)]


def _name_words(e: Entry) -> set[str]:
    out: set[str] = set()
    for name in (e.title, *e.aliases):
        words = split_honorific(name)[1].split()
        out.update(w for w in words if len(w) >= 3 and w not in _FILLER)
    return out


def _distinct_words(characters: list[Entry]) -> dict[str, str]:
    """{word: slug} for the name words only one character has, so "Hollis" can mean Hollis Wren while "Wren", shared by two,
    means neither."""
    owners: dict[str, set[str]] = {}
    for e in characters:
        for w in _name_words(e):
            owners.setdefault(w, set()).add(e.slug)
    return {w: next(iter(s)) for w, s in owners.items() if len(s) == 1}


def resolve(name, characters: list[Entry], player_slugs: set[str]) -> str:
    """The character `name` means ("player" for the protagonist), or "" when it is nobody on file or more than one."""
    raw = " ".join(str(name or "").split())[:TEXT_LIMIT]
    if not raw:
        return ""
    slug = slugify(raw)
    if slug in player_slugs or name_key(raw) in ("the player", _PLAYER):
        return _PLAYER
    if any(e.slug == slug for e in characters):
        return slug
    key = name_key(raw)
    for found in ([e for e in characters if name_key(e.title) == key],
                  [e for e in characters if key in {name_key(a) for a in e.aliases}]):
        if len(found) == 1:
            return found[0].slug
    bare = split_honorific(raw)[1]
    found = [e for e in characters if split_honorific(e.title)[1] == bare]
    if len(found) == 1:
        return found[0].slug
    return _distinct_words(characters).get(bare, "")


def named_in(e: Entry, text: str, distinct: dict[str, str]) -> bool:
    """Is this character named in `text` (lower case): by a name, an alias or a name word no one else has."""
    if any(trigger_hit(t, text) for t in (e.title, *e.aliases)):
        return True
    return any(slug == e.slug and trigger_hit(w, text) for w, slug in distinct.items())


def _plain_names(value, by_slug: dict[str, Entry]) -> str:
    """A memory in plain words. The model copies the summary's [[type:slug]] links into it, and a memory is read by the
    writer, which would copy them on into the story."""
    def name(m: re.Match) -> str:
        inside = m.group(1)
        slug = slugify(inside)
        if slug in by_slug:
            return by_slug[slug].title
        if slug == _PLAYER or name_key(inside) == "the player":
            return "the player"
        return inside.replace("-", " ") if inside == slug else inside       # a slug loses its hyphens; words stay as written
    said = _MEMORY_LINK_RE.sub(name, str(value or ""))
    return re.sub(r"\b(the)\s+the\b", r"\1", said, flags=re.I)          # "the [[the player]]" would read "the the player"


def _player_names(player_slugs: set[str]) -> set[str]:
    """The protagonist's own name, and its first word."""
    names = {s.replace("-", " ") for s in player_slugs} - {"me", "myself", "self", "protagonist"}
    return names | {n.split()[0] for n in names if len(n.split()) > 1 and len(n.split()[0]) >= 3}


def _names_player(said: str, player_slugs: set[str]) -> bool:
    """Does this sentence speak of the player: as "the player", "you", or by their name?"""
    low = said.lower()
    if re.search(r"(?<![\w-])(?:player|you|your|yours|yourself)(?![\w-])", low):
        return True
    return any(trigger_hit(n, low) for n in _player_names(player_slugs))


def _only_watched(said: str, player_slugs: set[str]) -> bool:
    """Does this sentence say the player merely saw or heard something?"""
    names = sorted({_PLAYER, "you", *_player_names(player_slugs)}, key=len, reverse=True)
    player = r"(?<![\w-])(?:" + "|".join(map(re.escape, names)) + r")(?![\w-])"
    low = said.lower()
    return bool(re.search(player + _WATCHED, low) or re.search(_SEEN_BY + player, low))


def _between_them(said: str, other: Entry, distinct: dict[str, str], player_slugs: set[str]) -> bool:
    """May a memory the model filed under the player be kept by `other` instead? Only when it can be something they both
    lived through: not the player merely watching, and not a sentence that speaks of neither of them (D-095 found "The
    theft of the coin pouch by Ulf Harker at night." given to the one robbed asleep, who then knew the thief)."""
    if _only_watched(said, player_slugs):
        return False
    return _names_player(said, player_slugs) or named_in(other, said.lower(), distinct)


def collect(items, characters: list[Entry], player_slugs: set[str], text: str,
            start: int, end: int) -> tuple[list[tuple[str, Memory]], list[str]]:
    """The memories a fold of turns start..end may keep, from what its model proposed: ([(slug, Memory)], [why one was
    refused]). `text` is those turns' words. Pure: it writes nothing."""
    if not isinstance(items, list):
        return [], ([] if items in (None, "") else ["the memories were not a list"])
    text = text.lower()
    by_slug = {e.slug: e for e in characters}
    distinct = _distinct_words(characters)
    found: list[tuple[str, Memory]] = []
    why: list[str] = []
    for item in items[:RAW_PER_FOLD]:
        if not isinstance(item, dict):
            why.append("one was not an object")
            continue
        said = _one_line(_plain_names(item.get("what"), by_slug))
        if len(said) < 8:
            why.append(f"{said!r:.40} says too little to be a memory")
            continue
        who = resolve(item.get("who"), characters, player_slugs)
        other = resolve(item.get("with"), characters, player_slugs)
        if who == _PLAYER:
            if not other or other == _PLAYER or not _between_them(said, by_slug[other], distinct, player_slugs):
                continue                        # by design: the player keeps their own history, so this is not a loss
            # Between the player and a character, so the character keeps it. The model often files such a thing under the
            # player; measured, a gift to the player was filed that way every time and lost (D-094).
            who, other = other, _PLAYER
        elif other == _PLAYER and not _names_player(said, player_slugs):
            other = ""                          # "with: player" where the sentence has no player is the model's default
        if not who:
            why.append(f"no single character is called {str(item.get('who'))!r:.40}")
            continue
        if not named_in(by_slug[who], text, distinct):
            why.append(f"{who} is not named in those turns")
            continue
        if other == who:
            other = ""
        elif other and other != _PLAYER and not named_in(by_slug[other], text, distinct):
            # A person the turns never name is the usual sign of a wrong name: keep none of it.
            why.append(f"{who}: {other} is not named in those turns")
            continue
        kind = str(item.get("kind") or "").strip().lower()
        try:
            weight = max(1, min(5, int(item.get("weight", 3))))
        except (TypeError, ValueError, OverflowError):
            weight = 3
        found.append((who, Memory(text=said, kind=kind if kind in KINDS else "happened", other=other, weight=weight,
                                  start=start, end=end)))
    if len(items) > RAW_PER_FOLD:
        why.append(f"{len(items) - RAW_PER_FOLD} past the first {RAW_PER_FOLD} were not read")
    if len(found) > PER_FOLD:
        keep = sorted(range(len(found)), key=lambda i: (-found[i][1].weight, i))[:PER_FOLD]
        why.append(f"{len(found) - PER_FOLD} over the limit of {PER_FOLD} from one fold")
        found = [found[i] for i in sorted(keep)]
    return found, why


def add(store, new: list[tuple[str, Memory]], characters: list[Entry]) -> tuple[dict[str, int], list[str]]:
    """Add collected memories, skipping repeats and keeping each character within PER_CHARACTER: ({slug: how many were
    added}, [why one was not kept])."""
    if not new:
        return {}, []
    sheets = load(store)
    titles = {e.slug: e.title for e in characters}
    changed: dict[str, Sheet] = {}
    added: dict[str, list[Memory]] = {}
    why: list[str] = []
    for slug, memory in new:
        sheet = changed.get(slug) or sheets.get(slug) or Sheet(titles.get(slug, slug), [], [])
        if any(same_memory(memory, kept) for kept in sheet.memories):
            continue                            # said again, as later turns often do: nothing is lost
        sheet.memories = [*sheet.memories, memory]
        sheet.title = titles.get(slug) or sheet.title
        changed[slug] = sheet
        added.setdefault(slug, []).append(memory)
    for slug, sheet in changed.items():
        sheet.memories, gone = trim(sheet.memories)
        lost = [m for m in added.get(slug, []) if m in gone]
        added[slug] = [m for m in added.get(slug, []) if m not in gone]
        if lost:
            why.append(f"{slug}: no room for {len(lost)} new one(s) beside what is kept")
    save_sheets(store, changed)
    return {slug: len(ms) for slug, ms in added.items() if ms}, why


def replace(store, slug: str, title: str, lines: list[str], seen: list[str] | None = None) -> None:
    """The editor's save. `seen` is what the editor showed when it opened: a line added since (a fold finishing while the
    editor was open) is kept, and only what the author removed is removed."""
    current = load(store).get(slug) or Sheet(title, [], [])
    new = [m for m in (parse_line(x) for x in lines) if m]
    if seen is not None:
        shown = {m.line() for m in (parse_line(x) for x in seen) if m}
        arrived = [m for m in current.memories if m.line() not in shown]
        have = {m.line() for m in new}
        new += [m for m in arrived if m.line() not in have]
    current.title = title or current.title
    current.memories, _gone = trim(new)
    save_sheets(store, {slug: current})


def remove(store, slug: str) -> None:
    if slug in load(store):
        save_sheets(store, {slug: None})


def move(store, old: str, new: str, title: str = "") -> None:
    """A character renamed (a new slug) or merged into another: their memories go with them, near-copies once, and lines
    about the old slug point at the new one."""
    if old == new:
        return
    sheets = load(store)
    changes: dict[str, Sheet | None] = {}
    gone = sheets.get(old)
    if gone is not None:
        into = sheets.get(new) or Sheet(title or gone.title, [], [])
        for m in gone.memories:
            if not any(same_memory(m, kept) for kept in into.memories):
                into.memories.append(m)
        into.memories.sort(key=lambda m: (m.end > 0, m.end))        # the author's first, then in the order they happened
        into.notes += [n for n in gone.notes if n not in into.notes]
        into.memories, _ = trim(into.memories)
        into.memories = [dataclasses.replace(m, other="") if m.other in (old, new) else m for m in into.memories]
        changes[new] = into
        changes[old] = None
    for slug, sheet in sheets.items():
        if slug == old or (slug == new and slug in changes):
            continue
        if not any(m.other == old for m in sheet.memories):
            continue
        sheet.memories = [dataclasses.replace(m, other="" if new == slug else new) if m.other == old else m for m in sheet.memories]
        changes[slug] = sheet
    save_sheets(store, changes)


def involves(store, slugs: set[str]) -> bool:
    """Does any of these characters remember something, or is anything remembered about one of them?"""
    return any(slug in slugs or any(m.other in slugs for m in sheet.memories) for slug, sheet in load(store).items())


def forget_after(store, turn_n: int) -> int:
    """Drop collected memories from turns past `turn_n` (a branch, or an undo past a fold: they are collected again when
    those turns fold again). The author's lines stay. Returns how many went."""
    changes: dict[str, Sheet] = {}
    gone = 0
    for slug, sheet in load(store).items():
        kept = [m for m in sheet.memories if m.by_hand or m.end <= turn_n]
        if len(kept) != len(sheet.memories):
            gone += len(sheet.memories) - len(kept)
            sheet.memories = kept
            changes[slug] = sheet
    save_sheets(store, changes)
    return gone


# --- which turns have been read for memories ------------------------------------------------------------------------------
# Kept in the fold state, as [[first, last], ...] of 1-based turns. A fold that asked for memories reads its turns; the
# catch-up reads the rest of what is folded (stories from before this, or folds made while the switch was off).

def ranges(value) -> list[list[int]]:
    """A stored list, cleaned: whole numbers, in order, overlaps and neighbours joined. Anything else is dropped."""
    good = sorted([a, b] for a, b in (r for r in (value if isinstance(value, list) else [])
                                     if isinstance(r, list) and len(r) == 2)
                  if type(a) is int and type(b) is int and 1 <= a <= b)
    out: list[list[int]] = []
    for a, b in good:
        if out and a <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def add_range(value, first: int, last: int) -> list[list[int]]:
    return ranges(ranges(value) + [[first, last]])


def clip_ranges(value, last: int) -> list[list[int]]:
    return [[a, min(b, last)] for a, b in ranges(value) if a <= last]


def unread(value, last: int) -> list[tuple[int, int]]:
    """The turns from 1 to `last` that no range covers, as (first, last) gaps."""
    out, at = [], 1
    for a, b in clip_ranges(value, last):
        if a > at:
            out.append((at, a - 1))
        at = b + 1
    if at <= last:
        out.append((at, last))
    return out


def present(characters: list[Entry], text: str) -> list[Entry]:
    """The characters `text` names."""
    distinct = _distinct_words(characters)
    said = text.lower()
    return [e for e in characters if named_in(e, said, distinct)]


# --- what the writer sees ------------------------------------------------------------------------------------------------

def select(memories: list[Memory], shown: int = SHOWN, chars: int = SHOWN_CHARS) -> list[Memory]:
    """The few the writer sees: two thirds the weightiest (newest first among equals, the author's counting as 5), the rest
    the newest of what is left, printed in the order they happened (the author's own first)."""
    order = list(range(len(memories)))
    weighty = sorted(order, key=lambda i: (-memories[i].weight, -memories[i].end, -i))[:max(1, shown * 2 // 3)]
    newest = sorted((i for i in order if i not in weighty), key=lambda i: (-memories[i].end, -i))
    picked: list[int] = []
    used = 0
    for i in [*weighty, *newest]:
        cost = len(memories[i].text) + 3
        if len(picked) >= shown or used + cost > chars:
            continue
        picked.append(i)
        used += cost
    return [memories[i] for i in sorted(picked, key=lambda i: (memories[i].end > 0, memories[i].end, i))]


def block(title: str, memories: list[Memory]) -> str:
    chosen = select(memories)
    if not chosen:
        return ""
    return f"{title} remembers:\n" + "\n".join(f"- {_safe(m.text)}" for m in chosen)


def section(store, characters: list[Entry]) -> str:
    """The memories of the characters in play (given weightiest card first), or "" when there are none."""
    sheets = load(store)
    out: list[str] = []
    used = 0
    for e in characters:
        sheet = sheets.get(e.slug)
        text = block(e.title, sheet.memories) if sheet else ""
        if not text or used + len(text) > SECTION_CHARS:
            continue
        out.append(text)
        used += len(text) + 2
    return "\n\n".join(out)

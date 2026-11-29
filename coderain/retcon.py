"""Changing an established fact (D-089): a retcon the owner asks for, never one the app makes up.

A fact of a story is written down in many places: cards, facts, summaries, the timeline, characters' memories, and the
recent turns the writer reads word for word. Editing one file leaves the others saying the old thing, and the next summary
of old turns can write it straight back. So a change is two things:

  * a statement of what is true now, kept in `memory/author-changes.md`. The writer is told it every turn, above anything
    that disagrees, and so is every later summary and catch-up, so the old version is not recorded again.
  * optionally, a wording replacement across the story's memory files. It rewrites only words a reader would read: never a
    slug, an entry's anchor, a [[link]], an attribute's name or a memory's tag. Every line it changes is noted with what it
    was, so the change can be undone line by line; a line changed again since is left as it is and reported.

The transcript is never rewritten (a turn has its own editor). A character's looks are the canon reader's, which has its own
corrections (D-028).
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import charmemory
from .memory import AUTHOR_CHANGES_TITLE as SECTION_TITLE
from .templates import FILE_SKELETONS

FILE = "memory/author-changes.md"
UNDO_DIR = ".retcon"
TEXT_LIMIT = 300             # the statement
WORDING_LIMIT = 200          # the wording replaced, and its replacement
SHOWN = 20                   # the newest statements the writer and the summaries are told
SHOWN_CHARS = 2500
FOLD_HEAD = "THE AUTHOR HAS CHANGED THESE (true now; do not record the older version):"
_ID_RE = re.compile(r"^r\d{1,6}$")
_LINE_RE = re.compile(r"^-\s+(?:\[(r\d{1,6})\]\s+)?(.*\S)\s*$")
_HEADING = re.compile(r"^(##\s+)(.*?)(\s*\{#[^\s{}]+\}\s*)?$")
# A "key: value" line is a setting the app reads (stats, switches, a holder or a scene's index of slugs, a thread's
# open/resolved) unless its key is one of these, whose values are words a reader reads. A tie's notes are the third case.
_ATTR_LINE = re.compile(r"^([a-z][a-z0-9_-]{0,20}):(.*)$")
_PROSE_ATTRS = frozenset({"status", "when", "wants", "motivation", "strengths", "weaknesses", "personality", "goals",
                          "traits", "triggers", "aliases", "voice_lines", "objectives"})
_PROTECT = [re.compile(p) for p in (
    r"\{#[^\s{}]*\}",                                  # an entry's anchor
    r"\[\[[^\]]*\]\]",                                 # a [[type:slug]] link
    r"^[a-z][a-z0-9_-]{0,20}:",                        # an attribute's name
    r"^-\s+\[T[\d\s-]+\][^:]{0,80}/5:",                # a memory's tag
    r"^-\s+\[T[\d\s-]+\]",                             # a timeline line's turn range
)]
_FILES = ["premise.md", "world-bible.md", "player.md", "characters.md", "locations.md", "factions.md", "items.md",
          "canon-events.md", "threads.md", "events.md", "memory/scenes.md", "memory/arc.md", "memory/timeline.md",
          "memory/facts.md", charmemory.FILE]


# --- the statements ---------------------------------------------------------------------------------------------------

def changes(store) -> list[tuple[str, str]]:
    """(id or "" for a hand-written line, statement), oldest first."""
    out = []
    for line in store.read(FILE).splitlines():
        m = _LINE_RE.match(line.strip())
        if m:
            out.append((m.group(1) or "", " ".join(m.group(2).split())[:TEXT_LIMIT]))
    return out


def lines_for_prompt(store) -> str:
    """The newest statements, oldest of them first, as "- " lines; "" when there are none."""
    picked: list[str] = []
    used = 0
    for _id, text in reversed(changes(store)[-SHOWN:]):
        if used + len(text) + 3 > SHOWN_CHARS:
            break
        picked.append(f"- {text}")
        used += len(text) + 3
    return "\n".join(reversed(picked))


def for_fold(store) -> str:
    """What a summary request is told first, or ""."""
    said = lines_for_prompt(store)
    return f"{FOLD_HEAD}\n{said}\n\n" if said else ""


# --- the wording replacement --------------------------------------------------------------------------------------------

def _targets(store) -> list[str]:
    return list(dict.fromkeys(_FILES + store.custom_files()))


def _pattern(old: str) -> re.Pattern:
    # Whole words, and never part of a slug ("corwin-tide") or a path.
    return re.compile(r"(?<![\w\-#{/])" + re.escape(old) + r"(?![\w\-}/])", re.IGNORECASE)


def _tie_notes(line: str, pattern: re.Pattern, new: str) -> str:
    """A `relationships:` line with only the notes reworded: each tie's key is the other one's slug (memory.parse_ties)."""
    def part(p: str) -> str:
        sep = ":" if ":" in p else "=" if "=" in p else ""
        if not sep:
            return p                                   # a tie with no note: only the key
        key, note = p.split(sep, 1)
        return key + sep + pattern.sub(lambda _m: new, note)
    head, value = line.split(":", 1)
    return head + ":" + ";".join(part(p) for p in value.split(";"))


def replace_line(line: str, pattern: re.Pattern, new: str) -> str:
    """`line` with the wording replaced outside the parts that name things for the app."""
    heading = _HEADING.match(line)
    if heading:
        if not heading.group(3):          # no anchor: the title is what names it ("## Opening", a hand-written entry)
            return line
        return heading.group(1) + pattern.sub(lambda _m: new, heading.group(2)) + heading.group(3)
    attr = _ATTR_LINE.match(line)
    if attr:
        key = attr.group(1)
        if key == "relationships":
            return _tie_notes(line, pattern, new)
        if key not in _PROSE_ATTRS or (key == "status" and attr.group(2).strip().lower() in ("open", "resolved")):
            return line
    shielded = sorted((m.span() for p in _PROTECT for m in p.finditer(line)))
    out, at = [], 0
    for a, b in shielded:
        if a < at:                                   # overlapping an earlier one: keep the rest of it unchanged too
            if b > at:
                out.append(line[at:b])
                at = b
            continue
        out.append(pattern.sub(lambda _m: new, line[at:a]))
        out.append(line[a:b])
        at = b
    out.append(pattern.sub(lambda _m: new, line[at:]))
    return "".join(out)


def find(store, old: str, new: str = "") -> list[dict]:
    """Every line the replacement would change: [{"file", "line", "before", "after"}]."""
    old = " ".join(str(old or "").split())
    if not old:
        return []
    pattern = _pattern(old)
    out = []
    for rel in _targets(store):
        for i, line in enumerate(store.read(rel).splitlines()):
            after = replace_line(line, pattern, new if new else old.upper() + "\x00")
            if after != line:
                out.append({"file": rel, "line": i, "before": line, "after": after if new else line})
    return out


# --- making and undoing a change ---------------------------------------------------------------------------------------

def _clean(value, limit: int, what: str) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        raise ValueError(f"{what} can be at most {limit} characters")
    return text


def _next_id(store) -> str:
    used = [int(i[1:]) for i, _t in changes(store) if i]
    folder = Path(store.dir) / UNDO_DIR
    if folder.is_dir():
        used += [int(p.stem[1:]) for p in folder.glob("r*.json") if _ID_RE.match(p.stem)]
    return f"r{max(used, default=0) + 1}"


def _write_lines(store, rel: str, lines: list[str]) -> None:
    store.write(rel, "\n".join(lines) + "\n")


def apply(store, text: str, old: str = "", new: str = "") -> dict:
    """Record the statement and, when `old` is given, replace it with `new`. ValueError, writing nothing, when refused."""
    text = _clean(text, TEXT_LIMIT, "what is true now")
    old = _clean(old, WORDING_LIMIT, "the old wording")
    new = _clean(new, WORDING_LIMIT, "the new wording")
    if not text:
        raise ValueError("say what is true now")
    if old and (len(old) < 2 or not new):
        raise ValueError("to replace wording, give at least two characters of the old wording and what replaces it")
    if new and not old:
        raise ValueError("give the old wording the new one replaces")
    if old and old == new:
        raise ValueError("the old and new wording are the same")
    found = find(store, old, new) if old else []
    by_file: dict[str, list[dict]] = {}
    for hit in found:
        by_file.setdefault(hit["file"], []).append(hit)
    change_id = _next_id(store)
    record = {"id": change_id, "text": text, "old": old, "new": new, "at": time.strftime("%Y-%m-%d %H:%M"),
              "changes": [{"file": h["file"], "line": h["line"], "before": h["before"], "after": h["after"]} for h in found]}
    folder = Path(store.dir) / UNDO_DIR
    folder.mkdir(exist_ok=True)
    (folder / f"{change_id}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    for rel, hits in by_file.items():                   # the undo record is on disk before any file changes
        lines = store.read(rel).splitlines()
        for h in hits:
            lines[h["line"]] = h["after"]
        _write_lines(store, rel, lines)
    body = store.read(FILE) or FILE_SKELETONS[FILE]
    store.write(FILE, body.rstrip("\n") + f"\n- [{change_id}] {text}\n")
    return {"id": change_id, "lines": len(found), "files": sorted(by_file)}


def record(store, change_id: str) -> dict | None:
    if not _ID_RE.match(str(change_id or "")):
        return None
    try:
        got = json.loads((Path(store.dir) / UNDO_DIR / f"{change_id}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return got if isinstance(got, dict) else None


def undo(store, change_id: str) -> dict:
    """Put the changed lines back where they still say what the change made them say, and drop the statement. Lines changed
    again since are left and returned. KeyError when there is no such change."""
    got = record(store, change_id)
    if got is None:
        raise KeyError(change_id)
    restored, kept = 0, []
    by_file: dict[str, list[dict]] = {}
    for h in got.get("changes", []):
        if isinstance(h, dict) and h.get("file") in _targets(store):
            by_file.setdefault(h["file"], []).append(h)
    for rel, hits in by_file.items():
        lines = store.read(rel).splitlines()
        taken: set[int] = set()
        for h in hits:
            at = h.get("line", -1)
            if not (0 <= at < len(lines) and lines[at] == h["after"] and at not in taken):
                at = next((i for i, ln in enumerate(lines) if ln == h["after"] and i not in taken), -1)
            if at < 0:
                kept.append({"file": rel, "line": h["after"]})
                continue
            lines[at] = h["before"]
            taken.add(at)
            restored += 1
        _write_lines(store, rel, lines)
    mine = re.compile(rf"^\s*-\s+\[{change_id}\]\s")
    _write_lines(store, FILE, [ln for ln in store.read(FILE).splitlines() if not mine.match(ln)])
    (Path(store.dir) / UNDO_DIR / f"{change_id}.json").unlink(missing_ok=True)
    return {"restored": restored, "kept": kept}


def listing(store) -> list[dict]:
    """The statements, newest first, with what each replaced and whether it can be undone."""
    out = []
    for change_id, text in reversed(changes(store)):
        got = record(store, change_id) if change_id else None
        out.append({"id": change_id, "text": text, "undoable": got is not None,
                    "old": (got or {}).get("old", ""), "new": (got or {}).get("new", ""),
                    "lines": len((got or {}).get("changes", []))})
    return out

"""Phase 2: the fold pipeline.

After qualifying turns, fold the oldest short-term turns into a medium-tier scene
summary (memory/scenes.md), and fold accumulated scenes into the long-tier arc
(memory/arc.md). Following memory-rules.md, the summarizer also *promotes* durable
facts into their home files (characters, canon-events, threads, ...).

Reliability guards:
- the model emits strict JSON; we validate it before touching any file
- a pre-fold snapshot of the story folder (undo)
- slug dedupe via upsert (no duplicate entities)
- graceful degradation: an unparseable fold still advances (keeps a stub summary)
  so the pipeline never loops forever
"""
from __future__ import annotations

import re

from . import charmemory
from . import json_schemas
from . import retcon
from .config import facts_switch
from .llm import emit_json_ex
from .llm import stage as llm_stage
from .memory import (ENTITY_FILES, Entry, KIND_FILE, MemoryStore, _attr_true, name_key,
                     split_honorific, trigger_hit, usable_alias)

SCENE_INSTRUCTION = """\
You are the story's memory keeper. Fold the TURNS below into ONE concise scene
summary and update durable memory, following the memory rules. You are given the
CURRENT versions of relevant entities — when one changes, REWRITE its full entry
(stable identity + all still-true facts + the change), do not just append. Always
restate every still-true relationship, status, and detail; omitting one means it
no longer holds.

Return ONLY a JSON object, no prose, with this shape:
{
  "scene_summary": "<= 150 words. Reference entities by [[type:slug]] only; do not restate their details.",
  "timeline": "<= 20 words. A terse one-line shorthand of this block for the timeline index. Reference entities by [[type:slug]].",
  "time": {"day": 3, "phase": "evening", "note": "optional"},
  "characters": ["slug of every character present in these turns"],
  "locations": ["slug of every location visited"],
  "quests": ["slug of every thread/quest these turns touched"],
  "state_changes": ["terse machine-readable change, e.g. quests.missing-daughter -> active"],
  "facts": ["timeless world truths established here (NOT events), e.g. The capital is Asterhold"],
  "promotions": [
    {"kind": "character|location|faction|item|canon-event",
     "slug": "kebab-case-id", "title": "Display Name",
     "aliases": ["alt name"], "importance": 1-5,
     "status": "one-line current state (optional)",
     "when": "in-world time this became true (optional)",
     "cause": "canon-event importance>=4 ONLY: what caused it (the WHY)",
     "consequence": "canon-event importance>=4 ONLY: what it changed (the SO-WHAT)",
     "wants": "characters ONLY: their goal RIGHT NOW, one concrete line",
     "motivation": "characters ONLY: why they want it (the driver underneath)",
     "relationships": [{"with": "other-slug", "note": "ally / rival / owes debt"}],
     "detail": "FULL rewritten detail for this entity's home file"}
  ],
  "new_threads": [
    {"slug": "kebab-id", "title": "Thread name", "importance": 1-5,
     "detail": "what is unresolved"}
  ],
  "resolved_threads": ["slug-of-resolved-thread"],
  "chapter_goal_met": false
}
Set "chapter_goal_met" to true ONLY when an ACTIVE CHAPTER is given below AND these
turns show its goal has genuinely, fully landed — otherwise false. Do not advance a
chapter early.
"time" is optional — include it only if in-world time moved forward. "relationships"
only applies to characters. Only promote genuinely durable, story-relevant facts.
"""

# What the characters will remember (D-087), asked for in the same call when memory.character_memories is on, so remembering
# costs no extra model call. Code checks every one (charmemory.collect).
_MEMORY_FIELD = """\
  "memories": [
    {"who": "slug of the character who will remember it",
     "with": "slug of the other person, or player, or empty",
     "kind": "hurt|betrayed|helped|loved|promised|lost|happened", "weight": 1-5,
     "what": "one short sentence saying who did what to whom, using names"}
  ],
"""
# The two sentences added in D-095, from D-094's replies: a dream was kept as real, and most mistreatment between characters
# (a slap, throwing someone out, mockery) was never listed.
_MEMORY_RULE = """\
"memories" lists only things that actually happened in THESE TURNS and that a character will carry with them afterwards: being
hurt, struck, mocked, humiliated, thrown out, robbed or betrayed, being helped or saved, shown love or care or given something,
a promise made to them or broken, a loss, or something else of that weight, including what characters did to each other and
what the player did to them or for them. Leave out whatever did not happen: a dream, a wish, a plan, a threat that was not
carried out, a rumour, a boast or a lie told as true. Not ordinary talk. At most 8, and none for the player.
"""
_GOAL_KEY = '  "chapter_goal_met": false\n'
assert _GOAL_KEY in SCENE_INSTRUCTION
SCENE_INSTRUCTION_MEMORIES = SCENE_INSTRUCTION.replace(_GOAL_KEY, _MEMORY_FIELD + _GOAL_KEY) + _MEMORY_RULE

# The catch-up (D-088): the same memories, asked of turns folded before they were collected.
CATCH_UP_INSTRUCTION = """\
You are the story's memory keeper. Read the TURNS below, from earlier in the story, and list what the characters will carry
with them afterwards.

Return ONLY a JSON object, no prose, with this shape:
{
""" + _MEMORY_FIELD.rstrip().rstrip(",") + """
}
""" + _MEMORY_RULE
# The exact fields each request asks for, for a server that holds replies to a schema (D-092).
_SCHEMAS = {SCENE_INSTRUCTION_MEMORIES: json_schemas.SCENE_MEMORIES, CATCH_UP_INSTRUCTION: json_schemas.CATCH_UP}
# What one catch-up request reads at most: a few folds' worth, so one answer is not asked to cover a long stretch.
CATCH_UP_TURNS = 10
CATCH_UP_CHARS = 24000

ARC_INSTRUCTION = """\
Update the long-term ARC synopsis by folding in the older SCENE summaries below.
Keep it terse (<= 200 words total), chronological, and reference entities and
events by [[type:slug]] only.

Return ONLY a JSON object: {"arc": "<the updated synopsis>"}
"""
_SCHEMAS.update({SCENE_INSTRUCTION: json_schemas.SCENE, ARC_INSTRUCTION: json_schemas.ARC})


def _as_day(v) -> int:
    """Current day as an int for the monotonic guard; anything unusable = 0."""
    if isinstance(v, bool) or not isinstance(v, int):
        return 0
    return v


STR_LIMIT = 200      # free-text from a fold, mirroring validator.STR_CAP
# Prose from a fold: a scene summary, a promotion body, the arc synopsis. The
# instructions ask for 150-200 WORDS, so ~4k chars is far past anything
# legitimate while still stopping a runaway generation from becoming permanent
# context — a fold is one-way, and an oversized body is re-sent every turn after.
BODY_LIMIT = 4000
# An attr line holding MANY values (relationships, the episode indexes) gets its
# own bound — STR_LIMIT would fit about three of them.
REL_LIMIT = 800
# Items per model-supplied list in a fold. Mirrors validator.LIST_CAP: the
# validator bounds the per-turn channel, and this is the fold's.
LIST_LIMIT = 32
# Highest in-world day a fold may set. ~27,000 years of story is not a real
# ceiling for anyone; a bound that keeps the number short in every prompt is.
DAY_CAP = 10_000_000
# How far ahead of the live clock ONE fold may push the day. A year of timeskip
# is generous for a handful of turns; 2043 from day 5 is a model writing a
# calendar year, and that value is unrecoverable once accepted (see _apply_time).
MAX_FOLD_DAY_JUMP = 365


def _as_list(v) -> list:
    """Model-supplied lists, defensively. A scalar where a list belongs raised
    TypeError straight out of maybe_fold — leaving earlier promotions from the
    same object already on disk, the fold pointer unmoved, and the identical
    chunk re-folding (and re-crashing) on every following turn."""
    return v if isinstance(v, list) else []


def _join_bounded(parts: list[str], sep: str = ", ",
                  limit: int = REL_LIMIT) -> tuple[str, int]:
    """Join `parts` under `limit` chars WITHOUT ever cutting one in half.
    Returns (line, how many were dropped).

    Slicing the joined string at a character count left half a slug in the
    episode index: recall_entity then matched a phantom key ("ca") and missed
    the real one, and every entry after the cut vanished with no trace. Whole
    items only, and the caller logs what did not fit."""
    out, used = [], 0
    for p in parts:
        cost = len(p) + (len(sep) if out else 0)
        if used + cost > limit:
            break
        out.append(p)
        used += cost
    return sep.join(out), len(parts) - len(out)


def _one_line(v) -> str:
    """Collapse an attr value to a single line.

    Entry headers are `key: value` lines, and parse_entries stops at the first
    line that is not one. So a newline inside ANY attr value silently swallowed
    every attr after it: a promotion carrying status="wounded
hiding" lost the
    character's wants and motivation entirely, and because the rewrite path only
    re-attaches values that survived the parse, the very next fold that did not
    restate them made the loss permanent.

    Length is bounded here rather than at the call sites: every caller writes an
    attr line, only two of them remembered to trim, and an attr is re-rendered
    into context on every turn the entry activates.
    """
    return " ".join(str(v or "").split())[:STR_LIMIT]


def _turns_text(turns: list[dict]) -> str:
    out = []
    for t in turns:
        who = "PLAYER" if t["role"] == "player" else "NARRATOR"
        out.append(f"[{who}] {t['text']}")
    return "\n\n".join(out)


class Summarizer:
    def __init__(self, config, store: MemoryStore, llm, planner=None):
        self.cfg = config
        self.store = store
        self.llm = llm
        # The chapter planner (optional): seeded on the first fold and rolled
        # forward when a scene fold reports the active chapter's goal has landed —
        # so chapter planning never costs a per-turn call.
        self.planner = planner
        m = config.memory
        # Clamp >=2: retry/undo drop up to the last 2 turns, and the fold invariant
        # "folded turns are never in the droppable tail" only holds while at least
        # 2 turns stay verbatim after every fold (guards a pathological config).
        self.medium_after = max(2, int(m.get("medium_fold_after", 12)))
        # Sizes clamp >=1: size 0 would never advance the fold counter while
        # the due-condition stays true — an infinite loop of LLM calls.
        self.medium_size = max(1, int(m.get("medium_fold_size", 6)))
        # Snapshot retention bounds how far back a clean branch can reach
        # (SPEC-V2 §4.2) — each pre-fold snapshot is a branch restore point.
        self.snapshot_keep = max(1, int(m.get("snapshot_keep", 5)))
        self.long_after = int(m.get("long_fold_after", 8))
        self.long_size = max(1, int(m.get("long_fold_size", 4)))
        # Characters remember what happens to them (D-087): on unless the config says otherwise.
        self.remember = facts_switch(m, "character_memories")

    def scene_instruction(self) -> str:
        return SCENE_INSTRUCTION_MEMORIES if self.remember else SCENE_INSTRUCTION

    # --- LLM call: thinking ON, JSON out, one retry ---
    def _emit_json(self, instruction: str, payload: str, llm=None) -> dict | None:
        return self._emit_json_why(instruction, payload, llm)[0]

    def _emit_json_why(self, instruction: str, payload: str, llm=None) -> tuple[dict | None, str]:
        """The fold's one model call.

        emit_json_ex, not emit_json: the reason a fold's JSON failed is the most
        valuable line this engine can write, because a fold is ONE-WAY. When it
        comes back empty those turns are compressed to "(scene summary
        unavailable)" and the pointer advances anyway, so there is no second
        attempt and no later evidence of what went wrong. The wrapper that drops
        the reason left "scene 1 produced no summary" as the only trace —
        true, and useless for fixing it.
        """
        rules = self.store.read("memory-rules.md").strip()
        llm = self.llm if llm is None else llm
        with llm_stage(llm, "fold"):
            obj, err = emit_json_ex(llm, rules + "\n\n" + instruction,
                                    payload, schema=_SCHEMAS.get(instruction))
        if obj is None and err:
            self.store.log_degraded("fold", f"fold JSON failed: {err}"[:400])
        return obj, err or ""

    def _hold_resolved(self, slug: str, attrs: dict) -> bool:
        """Keep a resolved thread resolved. Returns whether it had to intervene.

        `resolved_threads` is the only door that closes a thread and there is no
        door that reopens one, so any fold output that would move a thread back to
        open is a mistake, not an authored transition. Two ways in, both real:
        a `status: open` from the model, and — with rewrite=True — a promotion
        that simply omits `status`, since merge_entry treats the managed keys as
        authoritative and a missing one as a deliberate clear. Either way the
        thread comes back into the open-threads block that rides every turn.
        Matches assemble()'s test exactly: only "resolved" counts as closed."""
        was = {e.slug: e for e in self.store.entries("threads.md")}.get(slug)
        if was is None or was.attrs.get("status", "open").lower() != "resolved":
            return False
        if attrs.get("status", "").lower() == "resolved":
            return False
        attrs["status"] = "resolved"
        return True

    # A slug the model built by prefixing the entry's KIND. Measured live:
    # qwen3:4b promoted the same character twice in one story, as
    # `shadow-figure` and `char-shadow-figure`, so the lorebook carried two
    # entries for one person — each with half the detail, both competing for the
    # same budget, and neither the "real" one. Stripping the redundant prefix
    # makes the second promotion MERGE into the first via merge_entry.
    #
    # Kind-scoped on purpose: only a character sheds "char-", only a location
    # sheds "loc-". A location genuinely called "Character Hall" keeps its slug,
    # because "character-" is never stripped from a location.
    _KIND_PREFIXES = {
        "character": ("character-", "char-", "npc-", "person-"),
        "location": ("location-", "loc-", "place-"),
        "faction": ("faction-", "group-"),
        "item": ("item-", "object-"),
        "thread": ("thread-", "quest-", "plot-"),
        "canon-event": ("canon-event-", "event-"),
    }

    @classmethod
    def _normalize_slug(cls, slug: str, kind: str) -> str:
        """Drop one redundant kind prefix. Never empties the slug."""
        for pre in cls._KIND_PREFIXES.get(kind, ()):
            if slug.startswith(pre) and len(slug) > len(pre) + 1:
                return slug[len(pre):]
        return slug

    def _player_slugs(self) -> set[str]:
        """Every slug that means "the protagonist".

        player.md already holds the player's sheet and rides EVERY prompt at
        priority 0. A fold that promotes the protagonist into characters.md
        creates a second, thinner copy of them which then competes with the real
        sheet for lore budget and can contradict it. Measured in a 14-turn local
        run: a `you` entry with an empty status, plus five more attempts on
        you/player/<the player's invented name> filling health.jsonl."""
        out = {"player", "you", "me", "myself", "self", "protagonist"}
        for e in self.store.entries("player.md"):
            for name in (e.slug, e.title, *e.aliases):
                s = _slugify(str(name))
                if s:
                    out.add(s)
        return out

    @staticmethod
    def _existing_slug(entries: list[Entry], slug: str, title: str) -> str:
        """The slug a promotion should be written under, so one name is one entry.

        The fold trusts the slug the model wrote and deduped by slug alone. A small local
        model does not reuse the slug it was shown: over 240 turns of a plain story it wrote
        `bram-halloran-4` and `bram-halloran-bram-halloran` for the existing `bram-halloran`,
        and each became a second entry (characters.md grew from 6 to 16 sections, the canon
        ledger from 6 characters to 15, and a name that two entries answer to cannot be
        attributed to either).

        A slug that already exists is used as written. Otherwise the title is looked up: the
        same name (case, punctuation and a leading "the" ignored) as an existing entry's title
        wins, preferring the entry made under that name's own slug. Only the whole TITLE
        matches. "Ottoline Wren" is not "Ottoline Pike", and a title that is merely listed as
        another entry's alias is not a match either: the same small models write wrong
        aliases (a dry run on a soak save had one character's name in another's alias list, and
        an alias rule would have folded the second character into the first). A doubtful match
        makes a new entry, because a duplicate can be merged later and a wrong merge cannot be
        undone."""
        if any(e.slug == slug for e in entries):
            return slug
        key = name_key(title)
        if not key:
            return slug
        same = [e for e in entries if name_key(e.title) == key]
        if same:
            return next((e.slug for e in same if e.slug == _slugify(title)), same[0].slug)
        return slug

    @staticmethod
    def _titled_slug(entries: list[Entry], title: str) -> str:
        """The character who is `title` with or without a title in front ("Master Renn" and "Renn"), or "" (D-083).

        Only when exactly ONE entry has that name under any title, and exactly one of the two names carries a title:
        "Mr Pike" and "Mrs Pike" are two people, and where "Renn" and "Sir Renn" are both on file, which one a "Captain
        Renn" is cannot be known. A surname is not enough ("Master Renn" is not taken to be "Tobiah Renn")."""
        said, bare = split_honorific(title)
        if not bare:
            return ""
        found = [e for e in entries if split_honorific(e.title)[1] == bare]
        if len(found) != 1 or bool(said) == bool(split_honorific(found[0].title)[0]):
            return ""
        return found[0].slug

    # --- apply validated promotions ---
    def _apply_promotions(self, obj: dict) -> list[str]:
        events: list[str] = []
        # Read once per fold, not once per promotion: entries() re-reads the file.
        player_slugs = self._player_slugs()
        registry: dict[str, list[Entry]] = {}      # rel -> its entries, dropped after a write
        for p in _as_list(obj.get("promotions")):
            if not isinstance(p, dict):
                continue
            kind = str(p.get("kind", "")).strip().lower()
            rel = KIND_FILE.get(kind)
            slug = self._normalize_slug(_slugify(str(p.get("slug", ""))), kind)
            # Through _one_line as well: Entry.render writes the title into the
            # `## {title}  {{#slug}}` header, so a newline there splits the entry
            # and the next promotion of the same slug creates a DUPLICATE.
            title = _one_line(p.get("title", "")) or slug
            detail = str(p.get("detail", "")).strip()[:BODY_LIMIT]
            # A one-character slug is never a real entity — it is what falls out
            # when a model emits a stray letter or a list gets iterated as
            # characters (the shape D-009 describes). deepseek-r1:8b wrote a `y`
            # entry into characters.md this way. Permanent lorebook noise for a
            # value that cannot identify anything, so require two characters.
            if rel and slug and len(slug) < 2:
                self.store.log_degraded(
                    "fold", f"dropped a promotion: kind={kind!r:.40} slug="
                            f"{slug!r:.40} is too short to name anything")
                continue
            if not rel or not slug or not detail:
                # Loudly. A promotion the fold meant to make and the engine
                # cannot is exactly the silent one-way loss invariant 2 is
                # about — and this branch also catches an unusable `kind`,
                # which an author reading health.jsonl can actually fix.
                self.store.log_degraded(
                    "fold", "dropped a promotion: "
                            f"kind={kind!r:.40} slug={str(p.get('slug'))!r:.40} "
                            f"{'(no detail)' if not detail else ''}")
                continue
            other_name = ""                 # the fold's own title, kept as an alias when it names an entry another way
            if rel in ENTITY_FILES:
                if rel not in registry:
                    registry[rel] = self.store.entries(rel)
                found = self._existing_slug(registry[rel], slug, title)
                if (found == slug and kind == "character"
                        and not any(e.slug == slug for e in registry[rel])):
                    titled = self._titled_slug(registry[rel], title)
                    if titled:
                        found, other_name = titled, title
                        events.append(f"memory: {title} is {titled} by another name")
                if found != slug:
                    if not other_name:
                        events.append(f"memory: [[{kind}:{found}]] already exists; "
                                      f"the fold's slug {slug!r:.40} was merged into it")
                    slug = found
            if kind == "character" and slug in player_slugs:
                # Not a degradation — a promotion the engine is right to refuse.
                # Logged anyway so "why is there no `you` entry" has an answer in
                # the Context panel instead of looking like a lost fold.
                self.store.log_degraded(
                    "fold", f"skipped promoting the player as an NPC "
                            f"(slug={slug!r:.40}) — player.md is their sheet")
                continue
            attrs = {}
            if p.get("status"):
                attrs["status"] = _one_line(p["status"])
            if p.get("when"):
                attrs["when"] = _one_line(p["when"])
            # Live goals/motivations (memory-rules v10). Blank means "no change",
            # so a fold that doesn't mention them never wipes what's already there;
            # the rewrite path below re-attaches the previous values in that case.
            if kind == "character":
                for key in ("wants", "motivation"):
                    val = _one_line(p.get(key, ""))
                    if val:
                        attrs[key] = val
            rel_pairs = []
            # [:LIST_LIMIT] and [:STR_LIMIT], not just the joined cap below.
            # _slugify had no per-value bound, so ONE 3000-char `with` filled
            # the whole 800-char line and every real relationship after it was
            # dropped — silently, and a fold is one-way.
            for r in _as_list(p.get("relationships"))[:LIST_LIMIT]:
                if isinstance(r, dict) and r.get("with"):
                    rel_pairs.append(f"{_slugify(str(r['with'])[:STR_LIMIT])}: "
                                     f"{_one_line(r.get('note', ''))}")
            if rel_pairs:
                # Bounded, but NOT at _one_line's per-value STR_LIMIT: this one
                # attr holds every relationship a character has, and 200 chars is
                # three of them. Each individual note is already trimmed above,
                # and the join stops at a pair boundary — slicing the joined
                # string left half a note ("owes a debt f") on the last pair.
                attrs["relationships"], cut = _join_bounded(
                    [" ".join(r.split()) for r in rel_pairs], sep="; ")
                if cut:
                    self.store.log_degraded(
                        "fold", f"{slug}: {cut} relationship(s) did not fit the "
                                "entry and were dropped")
            # Causal chain for IMPORTANT events only (memory-rules v9): a
            # story-critical canon-event records why it happened and what it
            # changed, so the story stays coherent long after the raw turns fold
            # away. Ordinary beats skip this — verbose memory is re-sent every
            # future turn. Folded into the body (not the header) so it renders as
            # readable prose the writer sees, without inventing new lorebook attrs.
            importance = _clamp_int(p.get("importance", 3))
            if kind == "canon-event" and importance >= 4:
                cause = str(p.get("cause", "")).strip()
                conseq = str(p.get("consequence", "")).strip()
                tail = []
                if cause and cause.lower() not in detail.lower():
                    tail.append(f"Why: {cause}")
                if conseq and conseq.lower() not in detail.lower():
                    tail.append(f"So what: {conseq}")
                if tail:
                    detail = detail + "\n\n" + "\n".join(tail)
            aliases = p.get("aliases", [])
            if isinstance(aliases, str):
                # A bare string would iterate CHARACTER by character — every
                # one-letter alias then triggers on everything.
                aliases = [aliases]
            elif not isinstance(aliases, list):
                # A number or any other scalar raised TypeError straight out of
                # maybe_fold, aborting the fold AFTER earlier promotions in the
                # same object had already been written to disk.
                aliases = []
            # Each alias was already trimmed by _one_line; the LIST had no bound,
            # and aliases are the most expensive unbounded thing here — every one
            # is scanned against the story text by _entry_activates on every
            # turn, and the whole entry is re-rendered into every later fold
            # prompt. Nothing needs more than a handful of names.
            aliases = aliases[:LIST_LIMIT]
            taken = {name_key(title)}
            if rel in ENTITY_FILES:
                # Another entry's NAME is never this entry's alias. A small model wrote one
                # character's slug ("first-last") into another character's alias list; both
                # read as the same words, so the exact name matched two entities and the
                # canon reader refused every claim about the real owner (D-039). The registry
                # for `rel` is already loaded above for every entity promotion.
                taken |= {name_key(e.title) for e in registry[rel] if e.slug != slug}
            clean: list[str] = []
            for a in aliases:
                # aliases render as one comma-joined line, so a newline breaks the
                # header and a comma splits one alias in two.
                a = _one_line(a).replace(",", " ") if a else ""
                if usable_alias(a, taken):
                    clean.append(a)
                    taken.add(name_key(a))
            if other_name:                  # so the story's next mention of that name brings this character into play
                clean.insert(0, _one_line(other_name).replace(",", " "))
            entry = Entry(title=title, slug=slug, aliases=clean,
                          importance=importance,
                          attrs=attrs, body=detail)
            if rel == "threads.md" and self._hold_resolved(slug, entry.attrs):
                events.append(f"memory: [[thread:{slug}]] is resolved — the "
                              "promotion was not allowed to reopen it")
            # rewrite=True: the model was shown the current entry and returns the
            # full rewritten body, so replace (not append) it.
            self.store.merge_entry(rel, entry, rewrite=True)
            registry.pop(rel, None)                # the file changed: read it again if needed
            events.append(f"memory: promoted [[{kind}:{slug}]]")

        for t in _as_list(obj.get("new_threads")):
            if not isinstance(t, dict):
                continue
            slug = _slugify(str(t.get("slug", "")))
            detail = str(t.get("detail", "")).strip()[:BODY_LIMIT]
            if not slug or not detail:
                continue
            # Only OPEN a thread that isn't already on file. merge_entry does
            # {**existing.attrs, **new.attrs}, so a hardcoded "open" overwrote
            # status: resolved — a fold that merely re-mentions a closed quest
            # silently reopened it, and it returned to the open-threads block
            # that rides every turn.
            known = {e.slug: e for e in self.store.entries("threads.md")}
            attrs = {} if slug in known else {"status": "open"}
            # No _hold_resolved call here on purpose: this door merges WITHOUT
            # rewrite, so a known thread contributes no status at all and the
            # existing one survives. The promotions door needs the guard because
            # rewrite=True makes a missing status an intentional clear.
            self.store.merge_entry("threads.md", Entry(
                title=_one_line(t.get("title", "")) or slug, slug=slug,
                importance=_clamp_int(t.get("importance", 3)),
                attrs=attrs, body=detail))
            events.append(f"memory: new thread [[thread:{slug}]]")

        for slug in _as_list(obj.get("resolved_threads")):
            slug = _slugify(str(slug))
            existing = {e.slug: e for e in self.store.entries("threads.md")}
            if slug in existing:
                e = existing[slug]
                e.attrs["status"] = "resolved"
                self.store.upsert_entry("threads.md", e)
                events.append(f"memory: resolved [[thread:{slug}]]")
        return events

    def _apply_memories(self, obj: dict, turns: list[dict], start_turn: int) -> list[str]:
        """What the characters will remember of these turns (D-087). The model proposes; charmemory.collect checks every one."""
        if not obj.get("memories"):
            return []
        characters = self.store.entries("characters.md")
        said = "\n".join(str(t.get("text", "")) for t in turns)
        found, why = charmemory.collect(obj.get("memories"), characters, self._player_slugs(), said, start_turn,
                                        start_turn + len(turns) - 1)
        added, more = charmemory.add(self.store, found, characters)
        if why or more:
            self.store.log_degraded("memories", ("dropped: " + "; ".join(why + more))[:400])
        titles = {e.slug: e.title for e in characters}
        return [f"memory: {titles.get(slug, slug)} will remember {n} new thing{'s' if n != 1 else ''}"
                for slug, n in added.items()]

    def _mark_read_for_memories(self, first: int, last: int) -> None:
        state = self.store.state()
        state["memory_ranges"] = charmemory.add_range(state.get("memory_ranges"), first, last)
        self.store.write_state(state)

    def _duplicate_notice(self) -> list[str]:
        """Once per group: characters that may be one person under two entries, for the owner to merge or leave (D-088).
        Pure code, and nothing is merged here. Only characters are reported: places often share words honestly."""
        from .dedupe import _player_names, plan_for_store, similar_names      # dedupe imports this module
        try:
            characters = {"characters.md": self.store.entries("characters.md")}
            groups = [tuple(sorted((g.keep, *g.drop))) for g in plan_for_store(self.store) if g.rel == "characters.md"]
            groups += [tuple(sorted(e.slug for e in es))
                       for _rel, es in similar_names(characters, skip_names=_player_names(self.store))]
            state = self.store.state()
            seen = state.get("duplicates_noted")
            noted = {tuple(g) for g in (seen if isinstance(seen, list) else []) if isinstance(g, list)}
            new = [g for g in dict.fromkeys(groups) if g not in noted]
            if not new:
                return []
            state["duplicates_noted"] = [list(g) for g in sorted(noted | set(new))][-200:]
            self.store.write_state(state)
            titles = {e.slug: e.title for e in characters["characters.md"]}
            return [f"memory: {' and '.join(titles.get(x, x) for x in g)} may be one and the same: see Memory, then "
                    "Duplicates" for g in new[:3]]
        except Exception as e:  # noqa: BLE001 - a notice must never cost a fold
            self.store.log_degraded("fold", f"duplicate check failed: {type(e).__name__}: {e}"[:300])
            return []

    # --- reading earlier turns for memories (D-088) ---------------------------
    def memory_gaps(self) -> list[tuple[int, int]]:
        """Folded turns not yet read for memories, as (first, last) parts one request can read."""
        turns = self.store.turns()
        state = self.store.state()
        try:
            folded = min(int(state.get("folded_turns", 0) or 0), len(turns))
        except (TypeError, ValueError):
            return []
        parts: list[tuple[int, int]] = []
        for first, last in charmemory.unread(state.get("memory_ranges"), folded):
            start, size = first, 0
            for i in range(first, last + 1):
                chars = len(str(turns[i - 1].get("text", "")))
                if i > start and (i - start >= CATCH_UP_TURNS or size + chars > CATCH_UP_CHARS):
                    parts.append((start, i - 1))
                    start, size = i, 0
                size += chars
            parts.append((start, last))
        return parts

    def catch_up_step(self) -> dict | None:
        """The next unread part as a request, or None when all is read. A part that names no character on file is marked
        read without a model call. Reads and writes the story: hold the turn lock."""
        for first, last in self.memory_gaps():
            turns = self.store.turns()[first - 1:last]
            here = charmemory.present(self.store.entries("characters.md"), "\n".join(str(t.get("text", "")) for t in turns))
            if not here:
                self._mark_read_for_memories(first, last)
                continue
            names = "\n".join(f"- {e.slug}: {e.title}" + (f" (also: {', '.join(e.aliases)})" if e.aliases else "")
                              for e in here)
            return {"first": first, "last": last, "chunk": turns,
                    "payload": retcon.for_fold(self.store)
                    + f"CHARACTERS ON FILE (use these slugs):\n{names}\n\nTURNS:\n{_turns_text(turns)}"}
        return None

    def ask_memories(self, step: dict, llm=None) -> tuple[dict | None, str]:
        """The part's model call: (the answer, or None and why). It writes nothing but a health line when it fails."""
        return self._emit_json_why(CATCH_UP_INSTRUCTION, step["payload"], llm)

    def apply_catch_up(self, step: dict, obj: dict) -> list[str] | None:
        """Keep the answer's memories if the turns it read are still the story's. None: outdated, nothing written. Hold the
        turn lock."""
        turns = self.store.turns()[step["first"] - 1:step["last"]]
        if _turn_keys(turns) != _turn_keys(step["chunk"]):
            return None
        events = self._apply_memories(obj, turns, step["first"])
        self._mark_read_for_memories(step["first"], step["last"])
        return events

    def _apply_time(self, obj: dict) -> list[str]:
        t = obj.get("time")
        if not isinstance(t, dict):
            return []
        state = self.store.world_state()
        tm = state.get("time")
        if not isinstance(tm, dict):
            tm = {}
            state["time"] = tm
        changed = False
        day = t.get("day")
        # Fold-time time is a FALLBACK (Wave 1): the per-turn time_advance delta
        # is the driver now, so a fold summarizing OLDER turns must never rewind
        # the clock. Day applies only monotonically; phase/note only when the
        # fold's day is at (or past) the live one — a Day-2 fold running after
        # play reached Day 3 must not drag the phase back to "evening".
        cur_day = _as_day(tm.get("day"))
        fold_day = day if isinstance(day, int) and not isinstance(day, bool) \
            else None
        # Magnitude-bounded. validator._valid_time caps the per-turn time_advance
        # at 1 day (30 across a scene break); the fold is the one writer that
        # sets `day` ABSOLUTELY, and it had no bound at all — a 4000-digit day
        # rendered into the priority-1 "Time" section of every prompt and into
        # the scene's `when:` attr.
        #
        # REJECTED, not clamped. Clamping is right for a relative advance, but
        # here it turns a rejectable value into a permanent wrong one: the
        # monotonic guard below means nothing can move the day back, so a single
        # hallucinated 1e9 pinned the clock at the cap AND froze every later
        # fold's phase/note, since none of them ever compare >= again.
        # Two bounds, because the absolute one is not the one that bites.
        # DAY_CAP catches absurd magnitudes (a 4000-digit day). The realistic
        # hallucination is a YEAR — "day": 2043 — which sails under a 10-million
        # ceiling, and then the monotonic guard below makes it PERMANENT: no
        # later fold can move the day back, and phase/note only apply when the
        # fold's day is >= the live one, so the whole clock freezes. Seen live on
        # a 744-turn save stuck at "Day 2043, deep night".
        #
        # So also bound the JUMP. A fold summarizes a handful of turns; it may
        # legitimately cross a long timeskip, but not leap centuries. Rejecting
        # (not clamping) leaves fold_day None, which sets current_or_later True —
        # so phase and note keep updating even when the day is refused.
        too_big = fold_day is not None and not 0 <= fold_day <= DAY_CAP
        too_far = (fold_day is not None and not too_big
                   and fold_day > cur_day + MAX_FOLD_DAY_JUMP)
        if too_big or too_far:
            why = ("out-of-range" if too_big else
                   f"a {fold_day - cur_day}-day jump (looks like a year, not a "
                   f"story day)")
            self.store.log_degraded(
                "fold-time", f"ignored {why} day ({fold_day!s:.40}); "
                             f"the clock stays at day {cur_day}")
            fold_day = None
        if fold_day is not None and fold_day >= cur_day:
            tm["day"], changed = fold_day, True
        current_or_later = fold_day is None or fold_day >= cur_day
        # One line, bounded — the per-turn time_advance path already does this in
        # validator._valid_time, and the fold path is the one writer that skipped
        # it. clock_str() feeds attrs["when"] on every scene, which renders BEFORE
        # the episode-index attrs; a newline there ends the header parse, so the
        # characters/locations/quests index becomes body prose and recall_entity
        # goes dead for that scene. A fold is one-way, so it never comes back.
        if t.get("phase") and current_or_later:
            tm["phase"], changed = _one_line(t["phase"]), True
        if "note" in t and current_or_later:
            note = _one_line(t.get("note", ""))
            if note != tm.get("note", ""):
                tm["note"], changed = note, True
        if not changed:
            return []
        self.store.set_world_state(state)
        return [f"memory: time -> {self.store.clock_str()}"]

    def _existing_context(self, turns: list[dict]) -> str:
        """Show the model the current entries for entities mentioned in the turns,
        so it can rewrite (not append) them.

        Also names any CHARACTER present here that has no `wants:` yet. That is the
        backfill path for stories that began before goals existed: a character gets
        one the next time they actually appear, so an ongoing save fills in as it
        plays rather than needing a migration."""
        text = _turns_text(turns).lower()
        matched = [(rel, e) for rel, e in self.store.index().entries.values()
                   if any(trigger_hit(tok, text) for tok in e.triggers())]
        if not matched:
            return "EXISTING ENTITIES: (none relevant)"
        # Which 12 matters. This used to be an arbitrary first-12 slice of dict
        # order, so on a busy chunk (measured: 31 entities relevant in one) the
        # entities that got shown — and therefore the only ones that could be
        # UPDATED — were effectively random, quietly leaving major characters
        # stale. Rank by importance, then by how recently the text mentions them,
        # so the fold always sees the ones that matter most.
        def rank(item):
            _rel, e = item
            last = max((text.rfind(t.lower()) for t in e.triggers()), default=-1)
            return (-e.importance, -last)
        matched.sort(key=rank)
        shown, overflow = matched[:12], matched[12:]
        out = ("EXISTING ENTITIES (rewrite in full if they change):\n\n"
               + "\n\n".join(e.render() for _rel, e in shown))
        # Never let an entity vanish silently: name the rest so the model can
        # still promote one it must update (it can restate the full entry).
        if overflow:
            out += ("\n\nALSO PRESENT (not shown in full — promote one only if "
                    "these turns genuinely change it): "
                    + ", ".join(f"{e.title} [[{e.slug}]]" for _rel, e in overflow))
        goalless = [e.title for rel, e in shown
                    if rel == "characters.md"
                    and not str(e.attrs.get("wants", "")).strip()]
        if goalless:
            out += ("\n\nNO GOAL RECORDED YET for: " + ", ".join(goalless)
                    + ". These characters act in these turns, so infer a concrete "
                      "`wants` (what they are after right now) and `motivation` "
                      "(why) for each from what they actually do and say, and "
                      "include them in that character's promotion.")
        return out

    # --- the folds ---
    def _fold_scene(self, turns: list[dict], scene_no: int,
                    start_turn: int) -> list[str]:
        payload, chapter_hint = self._scene_request(turns)
        obj = self._emit_json(self.scene_instruction(), payload)
        return self._apply_scene(obj, turns, scene_no, start_turn, chapter_hint)

    def _scene_request(self, turns: list[dict]) -> tuple[str, str]:
        """(what a scene fold of `turns` asks the model, the chapter hint it carries)."""
        # Hand the active chapter to the fold so it can report chapter_goal_met for
        # free (no extra call). Empty string when there's no outline.
        chapter_hint = self.planner.active_fold_hint() if self.planner else ""
        payload = retcon.for_fold(self.store) + self._existing_context(turns) \
            + (("\n\n" + chapter_hint) if chapter_hint else "") \
            + "\n\nTURNS:\n" + _turns_text(turns)
        return payload, chapter_hint

    def _apply_scene(self, obj: dict | None, turns: list[dict], scene_no: int,
                     start_turn: int, chapter_hint: str) -> list[str]:
        """Write what the model answered about `turns`: promotions, clock, facts, the scene, its timeline line, the chapter."""
        events = [f"memory: folded scene {scene_no}"]
        summary = ""
        shorthand = ""
        if obj:
            summary = str(obj.get("scene_summary", "")).strip()[:BODY_LIMIT]
            shorthand = str(obj.get("timeline", "")).strip()
            events += self._apply_promotions(obj)
            if self.remember:                # after the promotions, so someone first met in these turns can remember them
                events += self._apply_memories(obj, turns, start_turn)
                self._mark_read_for_memories(start_turn, start_turn + len(turns) - 1)
            events += self._duplicate_notice()
            events += self._apply_time(obj)  # update clock before stamping the scene
        if not summary:
            # A stubbed scene is memory permanently lost for those turns: the
            # fold pointer advances regardless (by design, so it can't loop), so
            # this is the one degradation that never gets a second chance.
            summary = "(scene summary unavailable)"
            self.store.log_degraded(
                "fold", f"scene {scene_no} produced no summary — "
                        f"turns {start_turn}-{start_turn + len(turns) - 1} "
                        "are only in the raw transcript")
        when = self.store.clock_str()
        # Source-turn range this block covers (1-based inclusive) — the pointer the
        # timeline shorthand hands back for on-demand detail recall.
        end_turn = start_turn + len(turns) - 1
        attrs = {"turns": f"{start_turn}-{end_turn}"}
        if when:
            attrs["when"] = when
        # Wave 2 episode metadata — OPTIONAL: a truncated/failed emission still
        # folds as prose (a fold NEVER blocks on metadata); the entity/quest
        # indexes simply skip this episode.
        if obj:
            # Bounded on all three axes (list length, per-value length, joined
            # length) like every other model-derived value. These were the last
            # ones with none of the three, and they are the worst place to
            # miss it: Entry.render emits attrs BEFORE the body, so an oversized
            # attr line pushes its own scene summary past the budget cut — the
            # fold destroyed the raw turns and its replacement can then never
            # reach the model. A fold is one-way, so it never comes back.
            for key in ("characters", "locations", "quests"):
                vals = obj.get(key)
                if isinstance(vals, list) and vals:
                    slugs = [_slugify(v) for v in vals[:LIST_LIMIT]
                             if str(v).strip()]
                    if slugs:
                        line, cut = _join_bounded(list(dict.fromkeys(slugs)))
                        attrs[key] = line
                        if cut:
                            self.store.log_degraded(
                                "fold", f"scene {scene_no}: {cut} {key} left out "
                                        "of the episode index (too many to fit)")
            changes = obj.get("state_changes")
            if isinstance(changes, list) and changes:
                line, cut = _join_bounded(
                    [" ".join(str(c).split())[:STR_LIMIT]
                     for c in changes[:LIST_LIMIT] if str(c).strip()], sep="; ")
                attrs["state_changes"] = line
                if cut:
                    self.store.log_degraded(
                        "fold", f"scene {scene_no}: {cut} state change(s) did "
                                "not fit the episode index")
            day = self.store.world_state().get("time", {}).get("day")
            if isinstance(day, int) and not isinstance(day, bool):
                attrs["day"] = str(day)
            new_facts = obj.get("facts")
            if isinstance(new_facts, list) and new_facts:
                n = self.store.add_facts([str(f) for f in new_facts])
                if n:
                    events.append(f"memory: +{n} established fact(s)")
        entry = Entry(title=f"Scene {scene_no}", slug=f"scene-{scene_no}",
                      attrs=attrs, body=summary)
        self.store.upsert_entry("memory/scenes.md", entry)
        self._append_timeline(start_turn, end_turn, when, shorthand or summary)
        # Roll the chapter plan forward when THIS fold reports the active chapter's
        # goal landed (only when a chapter was actually handed to the fold, so a
        # stray flag on an outline-less story can't advance anything).
        #
        # _attr_true, NOT `is True`. The strict identity check accepted only a real
        # JSON boolean, so a model answering "chapter_goal_met": "true" — a string,
        # which small local models produce constantly — was ignored in total
        # silence, and chapters never advanced on their own. Every other
        # model-supplied boolean in this engine goes through _attr_true
        # ("true"/"yes"/"1"/"on"); this was the one place that did not.
        if self.planner and chapter_hint and obj:
            met = obj.get("chapter_goal_met")
            if _attr_true(met):
                events += self.planner.complete_active()
            elif met not in (None, False, "", "false", "no", "0"):
                # Present, not recognisably true, not recognisably false. Advancing
                # is one-way, so refuse — but say so, because the symptom
                # ("chapters never advance") is otherwise invisible.
                self.store.log_degraded(
                    "fold", "chapter_goal_met was neither true nor false "
                            f"({met!r:.40}); the chapter did not advance")
        return events

    def refold_scene(self, scene_slug: str) -> dict:
        """Re-summarise ONE already-folded scene from its original turns.

        A fold is where a story quietly loses things: it rewrites ten turns into
        a paragraph, and if that paragraph drops a thread you find out fifty
        turns later. This is the second chance the pipeline never had.

        Deliberately narrower than the original fold: it regenerates the summary
        and the timeline line, and does NOT re-run promotions. By the time you
        redo a fold, the entities it touched may have been edited by hand or by
        later folds, and re-applying a stale promotion would undo that. Fixing
        the summary is the job here; entities have their own editor.

        Snapshots first, like every other fold, so the redo is itself undoable.
        """
        entry = next((e for e in self.store.entries("memory/scenes.md")
                      if e.slug == scene_slug), None)
        if entry is None:
            return {"ok": False, "error": f"no such scene: {scene_slug}"}
        rng = str(entry.attrs.get("turns", "")).strip()
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", rng)
        if not m:
            return {"ok": False,
                    "error": "this scene has no source-turn range to rebuild from"}
        start, end = int(m.group(1)), int(m.group(2))
        turns = self.store.turns()[start - 1:end]        # attrs are 1-based
        # The WHOLE range or nothing. A partial slice still summarizes, and the
        # result would replace a correct full summary with one built from the
        # surviving fragment — while attrs["turns"] and the [T..] timeline tag
        # keep claiming the original range, so recall points at turns the summary
        # no longer covers.
        if len(turns) != end - start + 1:
            return {"ok": False, "error": f"turns {rng} are no longer all in the "
                                          "transcript (branched or undone)"}
        self.store.snapshot(keep=self.snapshot_keep, reason="refold")
        payload = retcon.for_fold(self.store) + self._existing_context(turns) + "\n\nTURNS:\n" + _turns_text(turns)
        obj = self._emit_json(SCENE_INSTRUCTION, payload)
        summary = str((obj or {}).get("scene_summary", "")).strip()[:BODY_LIMIT]
        if not summary:
            self.store.log_degraded("refold", f"{scene_slug} produced no summary")
            return {"ok": False, "error": "the model returned no summary — "
                                          "the old one is untouched"}
        entry.body = summary
        self.store.upsert_entry("memory/scenes.md", entry)
        shorthand = str((obj or {}).get("timeline", "")).strip()
        self._replace_timeline(start, end, entry.attrs.get("when", ""),
                               shorthand or summary)
        return {"ok": True, "slug": scene_slug, "summary": summary}

    def _timeline_line(self, start: int, end: int, when: str, text: str) -> str:
        line = " ".join(str(text).split())          # collapse to a single line
        if len(line) > 160:
            line = line[:157].rstrip() + "…"
        stamp = f"{when}: " if when else ""
        return f"- [T{start}-{end}] {stamp}{line}"

    def _replace_timeline(self, start: int, end: int, when: str, text: str) -> None:
        """Swap the shorthand line for one turn range in place. A redo must not
        append a second line for the same range: the timeline is an index, and
        two entries for T6-10 make the recall pointer ambiguous."""
        tag = f"- [T{start}-{end}]"
        new = self._timeline_line(start, end, when, text)
        lines = self.store.read("memory/timeline.md").splitlines()
        out, replaced = [], False
        for ln in lines:
            if ln.lstrip().startswith(tag) and not replaced:
                out.append(new)
                replaced = True
            elif ln.lstrip().startswith(tag):
                continue                # drop any earlier duplicate for this range
            else:
                out.append(ln)
        if not replaced:
            out.append(new)
        self.store.write("memory/timeline.md", "\n".join(out) + "\n")

    def _append_timeline(self, start: int, end: int, when: str, text: str) -> None:
        """Append one fold-aligned shorthand line, tagged with its source-turn range
        so `store.recall_turns` can fetch the exact turns on demand."""
        line = " ".join(str(text).split())          # collapse to a single line
        if len(line) > 160:
            line = line[:157].rstrip() + "…"
        stamp = f"{when}: " if when else ""
        existing = self.store.read("memory/timeline.md") \
            or "# Timeline (turn index)\n"
        self.store.write("memory/timeline.md",
                         existing.rstrip("\n") + f"\n- [T{start}-{end}] {stamp}{line}\n")

    def _next_scene_no(self) -> int:
        """One past the HIGHEST scene number on file, not the scene COUNT.

        `len(scenes) + 1` collides the moment the file has a hole — a scene
        deleted by hand (memory/scenes.md is an editable file) or by a branch
        that dropped a middle range. The new scene reused `scene-N`,
        upsert_entry overwrote the old one, and a fold is one-way: that
        summary was the only remaining record of its turns."""
        highest = 0
        for sc in self.store.entries("memory/scenes.md"):
            m = re.fullmatch(r"scene-(\d+)", sc.slug or "")
            if m:
                highest = max(highest, int(m.group(1)))
        return highest + 1

    def _fold_arc(self, scenes: list[Entry]) -> list[str] | None:
        """Rewrite the arc synopsis to absorb `scenes`. Returns None when the
        model gave nothing usable — the caller must NOT advance the pointer on a
        None, or those scenes are marked absorbed by a synopsis that never
        mentions them. Unlike a scene fold there is nothing destructive here, so
        a failure can simply be retried on the next fold cycle."""
        return self._apply_arc(self._emit_json(ARC_INSTRUCTION, self._arc_request(scenes)))

    def _arc_request(self, scenes: list[Entry]) -> str:
        return retcon.for_fold(self.store) + "CURRENT ARC:\n" + (self.store.read("memory/arc.md")) \
            + "\n\nOLDER SCENES:\n" + "\n\n".join(e.render() for e in scenes)

    def _apply_arc(self, obj: dict | None) -> list[str] | None:
        """Write the new synopsis, or None when the model gave nothing usable."""
        if obj and str(obj.get("arc", "")).strip():
            # Demote any `## ` the model put INSIDE its synopsis. _arc_tail
            # preserves everything from the second top-level heading onward as
            # the author's, so a heading in the generated text was mistaken for
            # authored content and re-appended on every later arc fold: the file
            # grew by one stale copy per fold, unbounded, and rode every prompt
            # at priority 1. Entry.render demotes body headings for exactly this
            # reason; the arc writer is the other place it matters.
            #
            # Split on splitlines(), not `(?m)^` — VERBATIM the form in
            # Entry.render (memory.py), because the two are supposed to stay in
            # sync and the comment above already says so. They diverged anyway:
            # `^` breaks only on \n, while _arc_tail and store.beats() both scan
            # with splitlines(), which also breaks on \r \v \f \x1c \x1d \x1e,
            # NEL, U+2028 and U+2029. Model text carrying one of those forged a
            # live `## Beats` — a heading no author wrote, in the file
            # store.beats() reads, driving the per-turn "Beat n/m" block and the
            # beat_advance delta the validator checks against it. Plus the
            # unbounded per-fold growth this demotion was added to stop.
            arc = "\n".join(
                ("###" + ln[2:]) if re.match(r"##(?=\s)", ln) else ln
                for ln in str(obj["arc"]).strip().splitlines())[:BODY_LIMIT]
            self.store.write("memory/arc.md",
                             "# Arc synopsis (long-term)\n\n" + arc + "\n"
                             + self._arc_tail())
            return ["memory: updated arc"]
        return None

    def _arc_tail(self) -> str:
        """Authored sections of arc.md that the synopsis rewrite must not eat.

        `## Beats` lives in this same file and is AUTHORED, not generated:
        store.beats() reads it, it drives the per-turn "Beat n/m" block, and the
        beat_advance delta validates against it. Rewriting arc.md as just the
        synopsis deleted it on the first arc fold, and from then on the engine
        reported "no beat structure defined" as if none had ever been written.
        """
        lines = self.store.read("memory/arc.md").splitlines()
        for i, ln in enumerate(lines):
            # The synopsis is the first section; everything from the next
            # top-level heading onward is the author's and is preserved verbatim.
            if i and ln.startswith("## "):
                return "\n" + "\n".join(lines[i:]).rstrip("\n") + "\n"
        return ""

    # ---- folds in three moves: prepare, ask, apply (D-077) -------------------------------------------------------
    # A fold's model call is its slow part. Split from what it writes, it can run while the next turn is generated:
    # `next_step` and `apply_step` read and write the story (hold the turn lock), `ask` only calls the model. A step
    # whose story changed while the model answered is refused by `apply_step` and made again later. The ordinary,
    # inline fold below uses the same three moves, so the two cannot drift apart.
    def _arc_due(self, state: dict, scenes: list[Entry]) -> bool:
        # Holding the pointer on a failed arc fold (in apply_step) leaves this
        # condition true, and folds are checked after EVERY turn — so without a
        # stall marker a persistently failing arc call re-ran every single turn:
        # a model call and a full story snapshot each time, and the snapshot
        # retention pool evicted every real restore point within a few turns.
        # The payload doesn't shrink between attempts either, so a size-driven
        # failure never recovers on its own. Retry once per NEW scene instead —
        # the same cadence it had back when it advanced the pointer.
        folded_sc = int(state.get("folded_scenes", 0))
        return (len(scenes) - folded_sc > self.long_after
                and state.get("arc_fold_stalled_at") != len(scenes)
                and bool(scenes[folded_sc:folded_sc + self.long_size]))   # nothing to fold: never spin on an empty slice

    def _scene_due(self, state: dict) -> bool:
        return len(self.store.turns()) - int(state.get("folded_turns", 0)) > self.medium_after

    def due(self) -> bool:
        state = self.store.state()
        return self._scene_due(state) or self._arc_due(state, self.store.entries("memory/scenes.md"))

    def prepare(self, snapped: bool, on_stage=None) -> list[str]:
        """Before a step: one snapshot per run of folds (`snapped` says it is taken), and the chapter plan seeded."""
        events: list[str] = []
        if not snapped:
            self.store.snapshot(keep=self.snapshot_keep)
        # Seed the chapter plan on the first real fold — bundled with a call the
        # fold is making anyway, so it's rate-limited to fold cadence rather than
        # attempted every turn. Idempotent after the first success.
        if self.planner is not None and self._scene_due(self.store.state()):
            if self.planner.needs_seed() and on_stage:
                on_stage("Planning chapters")
            events += self.planner.ensure_seeded()
        return events

    def _active_chapter(self) -> str:
        active = self.planner.active() if self.planner else None
        return active.slug if active is not None else ""

    def next_step(self) -> dict | None:
        """What the next due fold will ask the model, with what it was made from; None when nothing is due."""
        state = self.store.state()
        if self._scene_due(state):
            folded = int(state.get("folded_turns", 0))
            chunk = self.store.turns()[folded:folded + self.medium_size]
            payload, hint = self._scene_request(chunk)
            return {"kind": "scene", "folded": folded, "chunk": chunk, "payload": payload, "hint": hint,
                    "chapter": self._active_chapter(), "note": f"Folding memory: scene {self._next_scene_no()}"}
        scenes = self.store.entries("memory/scenes.md")
        if self._arc_due(state, scenes):
            folded = int(state.get("folded_scenes", 0))
            chunk = scenes[folded:folded + self.long_size]
            return {"kind": "arc", "folded": folded, "renders": [e.render() for e in chunk],
                    "payload": self._arc_request(chunk), "arc": self.store.read("memory/arc.md"),
                    "note": f"Updating the long-term arc ({len(chunk)} scenes)"}
        return None

    def ask(self, step: dict, llm=None) -> dict | None:
        """The step's model call. It writes nothing but a health line when it fails."""
        instruction = self.scene_instruction() if step["kind"] == "scene" else ARC_INSTRUCTION
        if llm is None:
            return self._emit_json(instruction, step["payload"])
        return self._emit_json(instruction, step["payload"], llm=llm)

    def apply_step(self, step: dict, obj: dict | None) -> list[str] | None:
        """Write the step's answer if what it summarized is still what the story holds. None: outdated, nothing written."""
        state = self.store.state()
        if step["kind"] == "scene":
            folded = int(state.get("folded_turns", 0))
            chunk = self.store.turns()[folded:folded + len(step["chunk"])]
            if folded != step["folded"] or _turn_keys(chunk) != _turn_keys(step["chunk"]):
                return None
            # A chapter changed meanwhile: "its goal has landed" would be about the chapter the model was shown.
            hint = step["hint"] if self._active_chapter() == step["chapter"] else ""
            events = self._apply_scene(obj, chunk, self._next_scene_no(), folded + 1, hint)
            # Advance by the ACTUAL chunk length, never the configured size — a
            # short tail chunk (or a hand-edited size > after) must not overshoot
            # and silently drop the turns in between.
            state = self.store.state()
            state["folded_turns"] = folded + len(chunk)
            self.store.write_state(state)
            return events
        folded = int(state.get("folded_scenes", 0))
        scenes = self.store.entries("memory/scenes.md")
        chunk = scenes[folded:folded + len(step["renders"])]
        if (folded != step["folded"] or [e.render() for e in chunk] != step["renders"]
                or self.store.read("memory/arc.md") != step["arc"]):      # an arc edited by hand meanwhile is kept
            return None
        events = self._apply_arc(obj)
        if events is None:
            # Advancing here marked these scenes "absorbed into the arc" when
            # the synopsis had not changed at all: they left context the
            # moment they passed scenes_tail and nothing anywhere recorded
            # that they were never summarized. Leave the pointer where it is
            # so a later cycle retries; the stall marker stops it spinning.
            state["arc_fold_stalled_at"] = len(scenes)
            self.store.write_state(state)
            self.store.log_degraded(
                "arc-fold", f"{len(chunk)} scene(s) produced no synopsis; "
                            "pointer held, will retry when a new scene folds")
            return []
        # By the ACTUAL chunk length, never the configured size — the scene
        # fold above says exactly this in a comment, and the arc fold once
        # did the thing that comment warns about. With long_fold_size > long_fold_after
        # (both accepted by Settings) the counter overshot the scenes that
        # exist, and everything in the gap was never arc-folded: gone from
        # context the moment it passed scenes_tail.
        state["folded_scenes"] = folded + len(chunk)
        state.pop("arc_fold_stalled_at", None)   # it worked; clear the stall
        self.store.write_state(state)
        return events

    def maybe_fold(self, on_stage=None) -> list[str]:
        """Run any due folds; returns human-readable event strings.

        `on_stage` reports progress WHILE the folds run. This matters more than
        it looks: maybe_fold is called after the prose has already streamed, so
        without it the reader watches finished text next to a dead UI for the
        length of the most expensive call the engine makes (measured on a real
        save: ~4,300 output tokens per fold, on 1 turn in 7). It is a loop, too,
        so a backlog does several in a row.
        """
        events: list[str] = []
        snapped = False
        while self.due():
            events += self.prepare(snapped, on_stage)
            snapped = True
            step = self.next_step()
            if step is None:
                break
            if on_stage:
                on_stage(step["note"])
            got = self.apply_step(step, self.ask(step))
            if got is None:
                break          # something else changed the story under it: leave it for the next turn
            events += got
        return events


def _turn_keys(turns: list[dict]) -> list[tuple[str, str]]:
    return [(t.get("role", ""), t.get("text", "")) for t in turns]


def _slugify(s: str) -> str:
    """Slugify fold output, bounded to match validator._slug EXACTLY.

    Same order as that function — strip, truncate, then slugify — because the
    two are the read and write ends of one boundary and disagreeing is worse
    than either bound alone. The fold had no cap at all, so a 243-char slug
    (well within what a model emits for a descriptive one) landed in threads.md
    while every delta channel truncated the same name to 200 before looking it
    up: quest_update, reveal and event_fired all answered "no such thread" about
    a thread sitting on disk, and a fold is one-way, so it stayed unreachable
    for the life of the save. Delegates rather than re-implementing: a second
    copy of the rule is how the two drifted apart in the first place."""
    from .templates import slugify
    return slugify(str(s or "").strip()[:STR_LIMIT])


def _clamp_int(v, lo: int = 1, hi: int = 5) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return 3

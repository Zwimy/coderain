"""One turn through the Scribe: read the prose, validate, commit.

    prose -> Scribe (model) -> claims -> validate (code) -> ledger records

The roster handed to the Scribe is the story's known characters, those named in
the prose first. It is only there so the model uses the right names; the Scribe is
NOT shown canon's current values, because a model told "her hair is raven" will
tend to confirm it. Comparing a claim with canon is code's job.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from canon.scribe import Extraction, Scribe
from canon.state import Canon
from canon.store import Store
from canon.validate import Decision, Who, commit, validate


@dataclass
class TurnReport:
    turn: int
    extraction: Extraction
    decisions: list[Decision]
    committed: list
    focused_added: int = 0          # claims only the focused read found (D-091)
    focused_status: str = ""        # "" when there was no focused read

    def counts(self) -> dict:
        c = Counter(d.status for d in self.decisions)
        c["claims"] = len(self.extraction.claims)
        if self.focused_status:
            c["focused_added"] = self.focused_added
        c["rejected_shape"] = len(self.extraction.rejects)
        return dict(c)


def roster_for(canon: Canon, prose: str, limit: int = 40) -> list[dict]:
    low = prose.lower()

    def named(e) -> bool:
        return any(re.search(r"\b" + re.escape(n.lower()) + r"\b", low)
                   for n in [e["name"], *e["aliases"]])

    ents = list(canon.entities.values())
    ents.sort(key=lambda e: (not named(e), e["created_id"]))
    return [{"name": e["name"], "aliases": e["aliases"]} for e in ents[:limit]]


def named_one(canon: Canon, text: str, player: str | None = None) -> dict | None:
    """The one character other than the player that `text` names, by a name, an alias or a name word no other character
    has, as a roster entry; None when it names nobody or more than one."""
    low = text.lower()
    others = [(key, e) for key, e in canon.entities.items() if key != player]
    words: dict[str, set[str]] = {}
    for key, e in canon.entities.items():
        for name in (e["name"], *e["aliases"]):
            for w in re.findall(r"[a-z]{3,}", name.lower()):
                if w not in _NOT_A_NAME:
                    words.setdefault(w, set()).add(key)
    found = {}
    for key, e in others:
        names = [e["name"], *e["aliases"]]
        names += [w for w, owners in words.items() if owners == {key}]
        if any(re.search(r"(?<!\w)" + re.escape(n.lower()) + r"(?!\w)", low) for n in names if n.strip()):
            found[key] = e
    if len(found) != 1:
        return None
    e = next(iter(found.values()))
    return {"name": e["name"], "aliases": list(e["aliases"])}


_NOT_A_NAME = frozenset({"the", "and", "von", "van", "der", "del", "young", "old"})


def _merge_focused(ext: Extraction, focused: Extraction, focus: dict) -> int:
    """Add what the focused read found about its character that the full read did not. -> how many."""
    wanted = {n.strip().lower() for n in (focus["name"], *focus["aliases"])}

    def key(c):
        who = c.entity.strip().lower()
        return ("*" if who in wanted else who, c.slot, c.op, " ".join(c.value.lower().split()))
    have = {key(c) for c in ext.claims}
    added = 0
    for c in focused.claims:
        if c.entity.strip().lower() in wanted and key(c) not in have:
            ext.claims.append(c)
            have.add(key(c))
            added += 1
    ext.rejects += focused.rejects
    ext.seconds += focused.seconds
    ext.raw = f"{ext.raw}\n--- focused ---\n{focused.raw}"
    return added


def process_turn(store: Store, turn: int, prose: str, scribe: Scribe, *,
                 record_contradictions: bool = False, min_confidence: str = "medium",
                 create_unknown: bool = True, world_time: int | None = None,
                 roster_limit: int = 40, who: Who | None = None,
                 refused: dict | None = None, focus: dict | None = None) -> TurnReport:
    ext = scribe.extract(prose, roster_for(store.canon, prose, roster_limit))
    focused_added, focused_status = 0, ""
    if focus is not None and ext.status not in ("error", "empty_output"):
        # D-091: a second read about only the character the player's action named. A failure here costs only what it
        # might have added: the full read stands, and its claims go through the same checks as the focused ones.
        focused = scribe.extract(prose, [focus], only=focus["name"])
        focused_status = focused.status
        focused_added = _merge_focused(ext, focused, focus)
    decisions = validate(
        store.canon, ext.claims, prose, turn=turn, next_id=len(store.ledger) + 1,
        min_confidence=min_confidence, create_unknown=create_unknown,
        world_time=world_time, who=who, refused=refused)
    written = commit(store, decisions, record_contradictions=record_contradictions)
    return TurnReport(turn, ext, decisions, written, focused_added, focused_status)

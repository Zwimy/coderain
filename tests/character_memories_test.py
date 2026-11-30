"""Characters remember what happens to them (D-087).

What was missing. A character's card held who they are and what they want, but not what had happened to them: whoever hurt,
helped or loved them was only in the scene summaries, which fold into a short synopsis, so after enough turns a character
treated the person who broke their wrist like anyone else.

  1) a fold asks for memories and keeps what passes the checks, tagged with the turns they came from, in their own file
  2) refused: nobody on file by that name, a name two characters share, a character those turns never name, a "with" they
     never name, a non-object, too little said; the player's own are skipped quietly; refusals reach the health log
 2b) filed under the player but with a character: that character keeps it (D-094 measured the model doing this to events it
     was part of), but not what the player only saw or heard, nor a sentence naming neither of them (D-095: each had given a
     character knowledge they could not have); "with: player" is dropped when the sentence has no player; [[links]], also
     around names with spaces, become names
  3) a repeat is skipped without a health line; a different person or event is kept; at most 8 per fold, the weightiest
  4) 40 per character: the least weighty, oldest collected line goes first, never an author's line
  5) a later fold that rewrites the card leaves the memories alone; "<!--" in a memory or a note cannot hide other entries;
     the author's notes stay
  6) the writer gets the memories of the characters in play, at most 6 each, the weightiest and newest, in order, in a
     section of their own; not a hidden character's; a pinned card still reaches a tiny prompt
  7) with the switch off, folds neither ask for nor keep memories and the writer is not told them
  8) undo past a fold, and a branch, drop memories from turns no longer folded; the author's stay
  9) merging two entries for one person carries their memories and the lines about them; the merge's undo restores them
 10) the story editor reads them, saves changes without losing one a fold added meanwhile, moves them on a new slug, drops
     them with the character, and refuses a malformed list
 11) a companion's private chat knows what they remember
 12) the Settings switch is on unless turned off; the writer rules tell how to use memories
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-charmem-"))
os.environ["CODERAIN_HOME"] = str(WORK)

import server                                                                      # noqa: E402,F401
from fastapi.testclient import TestClient                                          # noqa: E402
from coderain import charmemory, dedupe, templates                                 # noqa: E402
from coderain.charmemory import Memory                                             # noqa: E402
from coderain.config import load_config                                            # noqa: E402
from coderain.engine import Engine                                                 # noqa: E402
from coderain.memory import Entry, Library, context_with_scene                     # noqa: E402
from coderain.summarizer import Summarizer                                         # noqa: E402

c = TestClient(server.app, raise_server_exceptions=False)
SECTION = charmemory.SECTION_TITLE
_n = [0]


class _Cfg:
    def __init__(self, **memory):
        self.memory = {"medium_fold_after": 4, "medium_fold_size": 4, **memory}


class Folder:
    """A fold model: answers each fold with the next JSON, and keeps the request."""

    def __init__(self, *replies):
        self.replies, self.asked = list(replies), []

    def complete(self, messages, **k):
        self.asked.append(messages[0]["content"])
        return json.dumps(self.replies.pop(0) if self.replies else {"scene_summary": "Nothing much."})


def card(title, body="", **attrs):
    return Entry(title=title, slug=title.lower().replace(" ", "-"), attrs=dict(attrs), body=body or f"{title} lives here.")


def story(*cards, turns=()):
    _n[0] += 1
    lib = Library(WORK / f"lib{_n[0]}")
    store = lib.store(lib.create_story(f"Mem {_n[0]}", "A ferry town."))
    for e in cards:
        store.upsert_entry("characters.md", e)
    for i, text in enumerate(turns):
        store.append_turn("player" if i % 2 == 0 else "narrator", text)
    return lib, store


TURNS = ("I grab Hollis's wrist at the quay.", "Hollis Wren cries out. Ottoline Pike pulls you off him.",
         "I apologise.", "Ottoline promises Hollis she will stay by him.", "I wait.", "Rain.", "I wait.", "Rain.")


def mem(who, what, kind="hurt", other="player", weight=4):
    return {"who": who, "with": other, "kind": kind, "weight": weight, "what": what}


def lines(store, slug):
    return [m.line() for m in charmemory.memories_of(store, slug)]


def health(store):
    return " ".join(h.get("reason", "") for h in store.health(50) if h.get("stage") == "memories")


def test_collected():
    """1."""
    lib, store = story(card("Hollis Wren"), card("Ottoline Pike"), turns=TURNS)
    llm = Folder({"scene_summary": "A fight at the quay.", "memories": [
        mem("hollis-wren", "The player twisted Hollis's wrist at the quay."),
        mem("Hollis", "Ottoline promised Hollis she would stay by him.", "promised", "ottoline-pike", 3),
        mem("ottoline-pike", "Ottoline pulled the player off Hollis.", "SAVED", "hollis-wren", 9)]})
    events = Summarizer(_Cfg(), store, llm).maybe_fold()
    assert '"memories"' in llm.asked[0] and "carry with them" in llm.asked[0], "the fold did not ask for memories"
    rule = " ".join(llm.asked[0].split())
    assert "Leave out whatever did not happen: a dream" in rule and "what characters did to each other" in rule, rule[-800:]
    from coderain.summarizer import CATCH_UP_INSTRUCTION
    assert "Leave out whatever did not happen" in " ".join(CATCH_UP_INSTRUCTION.split()), "the catch-up asks the old way"
    assert lines(store, "hollis-wren") == ["[T1-4] hurt, player, 4/5: The player twisted Hollis's wrist at the quay.",
                                           "[T1-4] promised, ottoline-pike, 3/5: Ottoline promised Hollis she would stay by him."], \
        lines(store, "hollis-wren")
    assert lines(store, "ottoline-pike") == ["[T1-4] happened, hollis-wren, 5/5: Ottoline pulled the player off Hollis."], \
        lines(store, "ottoline-pike")
    assert any("Hollis Wren will remember 2 new things" in e for e in events), events
    assert any("Ottoline Pike will remember 1 new thing" in e and "things" not in e for e in events), events
    text = store.read(charmemory.FILE)
    assert "## Hollis Wren  {#hollis-wren}" in text and "# What characters remember" in text, text
    assert "twisted" not in store.read("characters.md"), "a memory went into the card"
    print("1. a fold asks for memories and keeps the checked ones, tagged with their turns, in their own file")


def test_refused():
    """2."""
    lib, store = story(card("Hollis Wren"), card("Bram Wren"), card("Corwin Tide"), turns=TURNS)
    people = store.entries("characters.md")
    got, why = charmemory.collect([
        mem("nobody", "Someone struck a stranger hard."),
        mem("wren", "A Wren was struck at the quay."),
        mem("corwin-tide", "Corwin Tide was struck at the quay."),
        mem("hollis-wren", "Corwin struck Hollis Wren hard.", other="corwin-tide"),
        "not an object",
        mem("hollis-wren", "ouch"),
        mem("you", "You were pushed by Ottoline."),
        mem("hollis-wren", "The guard shoved Hollis into the water.", other="the guard"),
    ], people, {"you", "player"}, " ".join(TURNS), 1, 4)
    assert [(s, m.other, m.text) for s, m in got] == [("hollis-wren", "", "The guard shoved Hollis into the water.")], got
    said = " | ".join(why)
    for want in ("'nobody'", "'wren'", "corwin-tide is not named", "corwin-tide is not named in those turns", "not an object",
                 "too little"):
        assert want in said, (want, said)
    assert len(why) == 6, why
    assert charmemory.collect("no list", people, set(), "x", 1, 2) == ([], ["the memories were not a list"])
    assert charmemory.collect(None, people, set(), "x", 1, 2) == ([], [])
    s = Summarizer(_Cfg(), store, None)
    s._apply_memories({"memories": [mem("nobody", "Someone struck a stranger hard.")]}, [{"text": "I wait."}], 1)
    assert "'nobody'" in health(store), health(store)
    print("2. unknown, shared, unnamed and malformed ones are refused and logged; the player's own are skipped quietly")


def test_filed_under_the_player():
    """2b."""
    lib, store = story(card("Hollis Wren"), card("Corwin Tide"), turns=TURNS)
    people = store.entries("characters.md")
    got, why = charmemory.collect([
        mem("player", "Hollis gave the player a lantern.", "helped", "hollis-wren"),
        mem("you", "He let you keep the oar.", "helped", "hollis-wren"),
        mem("player", "The player waited all night.", other=""),
        mem("player", "The player thought about the sea.", other="player"),
        mem("player", "Corwin Tide stole the player's purse.", other="corwin-tide"),
    ], people, {"you", "player", "mira-vane"}, "Hollis hands you a lantern.", 1, 4)
    assert [(s, m.other, m.text) for s, m in got] == [
        ("hollis-wren", "player", "Hollis gave the player a lantern."),
        ("hollis-wren", "player", "He let you keep the oar.")], got
    assert why == ["corwin-tide is not named in those turns"], why
    got, _why = charmemory.collect([
        mem("hollis-wren", "He watched the ferry sink at the quay."),
        mem("hollis-wren", "Mira pulled him out of the water."),
        mem("hollis-wren", "[[char:hollis-wren]] met [[corwin-tide]] by [[loc:salt-market]] and [[player]]."),
    ], people, {"you", "player", "mira-vane"}, "Hollis and Corwin Tide at the quay with you.", 1, 4)
    assert [(m.other, m.text) for _s, m in got] == [
        ("", "He watched the ferry sink at the quay."),
        ("player", "Mira pulled him out of the water."),
        ("player", "Hollis Wren met Corwin Tide by salt market and the player.")], got
    got, _why = charmemory.collect(
        [mem("hollis-wren", "[[Hollis Wren]] met [[ corwin tide ]] at the [[Old Salt Market]] with [[the player]].")],
        people, {"you", "player"}, "Hollis and Corwin Tide meet.", 1, 4)
    assert [m.text for _s, m in got] == ["Hollis Wren met Corwin Tide at the Old Salt Market with the player."], got
    got, _why = charmemory.collect(
        [mem("hollis-wren", "The [[the player]] pulled him out of the [[the Deep]].", other="player")],
        people, {"you", "player"}, "Hollis at the water.", 1, 4)
    assert [m.text for _s, m in got] == ["The player pulled him out of the Deep."], got
    # D-095: filed under the player, these are the player's own after all: the player only saw or heard them, or the
    # sentence speaks of neither of the two. Each comes with one that stays between them.
    stays = ["The player watched over Hollis all night.", "Hollis was robbed in the night.",
             "You carried the trunk back for him.", "Mira watched out for Hollis on the road."]
    own = ["The player witnessed Hollis take the coins.", "The player had quietly watched Hollis sleep.",
           "Player overheard Hollis planning to leave.", "Hollis was seen by the player at the quay.",
           "Mira Vane witnessed Hollis open the strongbox.", "Mira watches Hollis count the money.",
           "The theft of the purse in the night."]
    for what, kept in [(w, True) for w in stays] + [(w, False) for w in own]:
        got, why = charmemory.collect([mem("player", what, "happened", "hollis-wren")], people,
                                      {"you", "player", "mira-vane"}, "Hollis waits.", 1, 4)
        assert ([(s, m.text) for s, m in got] == ([("hollis-wren", what)] if kept else [])) and why == [], (what, got, why)
    print("2b. what the player is part of is kept by the other one, not what the player only saw; a stray 'with: player' is "
          "dropped; links become names")


def test_repeats_and_limits():
    """3."""
    lib, store = story(card("Hollis Wren"), turns=TURNS)
    s = Summarizer(_Cfg(), store, None)
    turns = [{"text": t} for t in TURNS[:4]]
    s._apply_memories({"memories": [mem("hollis-wren", "The player twisted Hollis's wrist at the quay.")]}, turns, 1)
    again = s._apply_memories({"memories": [mem("hollis-wren", "The player twisted Hollis's wrist at the quay!"),
                                            mem("hollis-wren", "At the quay the player twisted the wrist of Hollis's.")]}, turns, 5)
    assert again == [] and len(lines(store, "hollis-wren")) == 1 and health(store) == "", (again, health(store))
    s._apply_memories({"memories": [mem("hollis-wren", "Ottoline twisted Hollis's wrist at the quay.", other="")]}, turns, 5)
    assert len(lines(store, "hollis-wren")) == 2, lines(store, "hollis-wren")
    many = [mem("hollis-wren", f"Hollis lost coin number {i} in the tavern.", "lost", "", 1 if i < 4 else 5) for i in range(12)]
    got, why = charmemory.collect(many, store.entries("characters.md"), set(), "hollis lost coins", 9, 12)
    assert len(got) == charmemory.PER_FOLD and [m.text.split()[4] for _s, m in got] == [str(i) for i in range(4, 12)], got
    assert any("over the limit" in w for w in why), why
    got, why = charmemory.collect(many * 3, store.entries("characters.md"), set(), "hollis lost coins", 9, 12)
    assert any("past the first 32" in w for w in why), why
    long = charmemory.collect([mem("hollis-wren", "Hollis " + "ran far " * 60)], store.entries("characters.md"), set(),
                              "hollis", 1, 1)[0][0][1].text
    assert len(long) <= charmemory.TEXT_LIMIT + 3 and long.endswith("...") and not long[:-3].endswith(" "), long
    print("3. repeats are skipped quietly, new events kept, 8 per fold by weight, one memory bounded")


def test_cap():
    """4."""
    lib, store = story(card("Hollis Wren"))
    old = [Memory("Hollis keeps his father's oar.")]                                                   # the author's
    old += [Memory(f"Thing {i} happened to Hollis.", "happened", "", 1 + (i % 5), i + 1, i + 1) for i in range(39)]
    charmemory.save_sheets(store, {"hollis-wren": charmemory.Sheet("Hollis Wren", old, [])})
    new = [("hollis-wren", Memory("The player saved Hollis from drowning.", "helped", "player", 5, 50, 53))]
    added, why = charmemory.add(store, new, store.entries("characters.md"))
    kept = charmemory.memories_of(store, "hollis-wren")
    texts = [m.text for m in kept]
    assert added == {"hollis-wren": 1} and why == [] and len(kept) == charmemory.PER_CHARACTER
    assert "Thing 0 happened to Hollis." not in texts, "the oldest of the least weighty should have gone first"
    assert "Thing 5 happened to Hollis." in texts and "Hollis keeps his father's oar." in texts
    charmemory.save_sheets(store, {"hollis-wren": charmemory.Sheet(
        "Hollis Wren", [Memory(f"Author line {i} about Hollis.") for i in range(40)], [])})
    added, why = charmemory.add(store, new, store.entries("characters.md"))
    assert added == {} and any("no room" in w for w in why), (added, why)
    assert len(charmemory.memories_of(store, "hollis-wren")) == 40
    print("4. 40 per character: the least weighty and oldest collected line goes first, the author's never")


def test_card_rewrite_and_safety():
    """5."""
    lib, store = story(card("Hollis Wren"), card("Ottoline Pike"), turns=TURNS)
    store.write(charmemory.FILE, templates.FILE_SKELETONS[charmemory.FILE]
                + "\n## Hollis Wren  {#hollis-wren}\n\n### His sheet, for me.\n- He hates the sea. <!-- a\n"
                + "\n## Ottoline Pike  {#ottoline-pike}\n\n- Ottoline lost her boat.\n")
    s = Summarizer(_Cfg(), store, None)
    s._apply_promotions({"promotions": [{"kind": "character", "slug": "hollis-wren", "title": "Hollis Wren",
                                         "detail": "A wholly new sheet."}]})
    s._apply_memories({"memories": [mem("hollis-wren", "The player twisted Hollis's <!-- wrist at the quay.")]},
                      [{"text": TURNS[0]}], 1)
    assert lines(store, "ottoline-pike") == ["Ottoline lost her boat."], store.read(charmemory.FILE)
    sheet = charmemory.load(store)["hollis-wren"]
    assert sheet.notes == ["### His sheet, for me."] and [m.text for m in sheet.memories] == [
        "He hates the sea. <!-- a", "The player twisted Hollis's <!-- wrist at the quay."], (sheet.notes, sheet.memories)
    assert charmemory.parse_line("- [T3] sulked, 2/5: odd") == Memory("[T3] sulked, 2/5: odd"), "unknown kind: the author's"
    assert charmemory.parse_line("- [T9-3] hurt, 2/5: odd").by_hand
    one = charmemory.parse_line("- [T7] lost, 2/5: A ring.")
    assert (one.start, one.end, one.other, one.line()) == (7, 7, "", "[T7] lost, 2/5: A ring.")
    print("5. a rewritten card keeps the memories; '<!--' hides nothing; the author's notes and odd lines are kept")


def shown(store, said, **k):
    return context_with_scene(store.assemble_parts([], said, **k)[0]) + store.assemble_parts([], said, **k)[1]


def test_what_the_writer_sees():
    """6."""
    lib, store = story(card("Hollis Wren"), card("Ottoline Pike"), card("Corwin Tide"),
                       card("Sable Quin", hidden="true"))
    ms = [Memory(f"Small thing {i}.", "happened", "", 1, i + 1, i + 1) for i in range(10)]
    ms.insert(3, Memory("Big betrayal.", "betrayed", "player", 5, 4, 4))
    charmemory.save_sheets(store, {"hollis-wren": charmemory.Sheet("Hollis Wren", ms, []),
                                   "corwin-tide": charmemory.Sheet("Corwin Tide", [Memory("Corwin lost his shop.")], []),
                                   "sable-quin": charmemory.Sheet("Sable Quin", [Memory("Sable poisoned the well.")], [])})
    msgs = store.assemble([], "I greet Hollis Wren and Sable Quin.")
    system = msgs[0]["content"]
    assert f"## {SECTION}\nHollis Wren remembers:" in system, system[-2000:]
    block = system.split(f"## {SECTION}\n")[1].split("\n## ")[0]
    got = [ln[2:] for ln in block.splitlines() if ln.startswith("- ")]
    assert got == ["Big betrayal.", "Small thing 5.", "Small thing 6.", "Small thing 7.", "Small thing 8.", "Small thing 9."], got
    assert "Corwin lost his shop." not in system, "a character not in play"
    assert "Sable poisoned the well." not in system, "a hidden character's memory gave them away"
    cached, volatile = store.assemble_parts([], "I greet Hollis Wren.", layout="cache")
    assert SECTION in volatile and SECTION not in cached[0]["content"], "what is in play changes with the action"
    store.upsert_entry("characters.md", card("Hollis Wren", "H" * 300, pinned="true"))
    # smaller than the pinned card: at the card's priority the smaller would be placed first and cut the card
    charmemory.save_sheets(store, {"hollis-wren": charmemory.Sheet(
        "Hollis Wren", [Memory(f"Hollis did thing {ch}.") for ch in "abcdef"], [])})
    roomy = store.assemble([], "I wait.")[0]["content"]
    assert SECTION in roomy and "H" * 300 in roomy
    always = len(roomy.split(f"## {SECTION}")[0].split("# STORY & MEMORY CONTEXT")[1])
    tiny = store.assemble([], "I wait.", budget_tokens=(always + 100) // 4)[0]["content"]
    assert "H" * 300 in tiny, "memories pushed a pinned card out of a tight prompt"
    pick = charmemory.select([Memory("x" * 400, "hurt", "", 5, 1, 1), Memory("y" * 400, "hurt", "", 5, 2, 2),
                              Memory("z" * 400, "hurt", "", 5, 3, 3)])
    assert len(pick) == 2, "past the character budget"
    print("6. the writer is told what the characters in play remember, a few each, in a section of their own, not hidden ones")


def _engine(store, **memory):
    cfg = load_config()
    cfg.generation.update({"trinity_brain": False, "think": False, "chapter_outline": False})
    cfg.memory.update({"medium_fold_after": 4, "medium_fold_size": 4, **memory})
    return Engine(cfg, store)


def test_switch_off():
    """7."""
    lib, store = story(card("Hollis Wren"), turns=TURNS)
    charmemory.save_sheets(store, {"hollis-wren": charmemory.Sheet("Hollis Wren", [Memory("Hollis fears water.")], [])})
    on = _engine(store)
    assert "Hollis fears water." in context_with_scene(on._messages([], "I greet Hollis Wren."))
    off = _engine(store, character_memories=False)
    assert "Hollis fears water." not in context_with_scene(off._messages([], "I greet Hollis Wren."))
    llm = Folder({"scene_summary": "A fight.", "memories": [mem("hollis-wren", "The player twisted Hollis's wrist.")]})
    Summarizer(_Cfg(character_memories=False), store, llm).maybe_fold()
    assert '"memories"' not in llm.asked[0] and lines(store, "hollis-wren") == ["Hollis fears water."]
    assert Summarizer(_Cfg(character_memories="false"), store, llm).remember is False
    print("7. switched off, folds neither ask for nor keep memories, and the writer is not told them")


def test_undo_and_branch():
    """8."""
    lib, store = story(card("Hollis Wren"), turns=TURNS)
    Summarizer(_Cfg(), store, Folder({"scene_summary": "A fight.", "memories": [
        mem("hollis-wren", "The player twisted Hollis's wrist at the quay.")]})).maybe_fold()
    assert len(lines(store, "hollis-wren")) == 1
    charmemory.add(store, [("hollis-wren", Memory("Hollis later lost a coin to the player.", "lost", "player", 2, 5, 8))],
                   store.entries("characters.md"))
    new = lib.store(lib.saves.branch(store.dir.name, 6)[0])
    assert lines(new, "hollis-wren") == ["[T1-4] hurt, player, 4/5: The player twisted Hollis's wrist at the quay."], \
        lines(new, "hollis-wren")
    charmemory.replace(store, "hollis-wren", "Hollis Wren", lines(store, "hollis-wren") + ["Hollis sings at night."])
    store.drop_last_turns(5)
    store.trim_folds_to_transcript()
    assert lines(store, "hollis-wren") == ["Hollis sings at night."], lines(store, "hollis-wren")
    print("8. a branch and an undo past a fold drop memories from turns no longer folded, and keep the author's")


def test_merge():
    """9."""
    lib, store = story(card("Renn"), card("Captain Renn"), card("Hollis Wren"))
    charmemory.save_sheets(store, {
        "renn": charmemory.Sheet("Renn", [Memory("Hollis saved Renn.", "helped", "hollis-wren", 5, 1, 4)], []),
        "captain-renn": charmemory.Sheet("Captain Renn", [
            Memory("Hollis saved Renn.", "helped", "hollis-wren", 5, 1, 4),
            Memory("Renn lost an eye.", "lost", "", 5, 5, 8), Memory("Renn blames himself.", "happened", "renn", 3, 9, 9)], []),
        "hollis-wren": charmemory.Sheet("Hollis Wren", [Memory("Captain Renn struck Hollis.", "hurt", "captain-renn", 4, 2, 2)], [])})
    quiet = story(card("Renn"), card("Captain Renn"), card("Hollis Wren"))[1]
    charmemory.save_sheets(quiet, {"hollis-wren": charmemory.Sheet("Hollis Wren", [Memory("Hollis fears water.")], [])})
    plain = dedupe.apply_merges(quiet, [dedupe.explicit_group(quiet, "renn", ["captain-renn"])])
    assert not (Path(plain["backup"]) / charmemory.FILE).exists(), "a merge that touches no memory backed the file up"
    before = store.read(charmemory.FILE)
    done = dedupe.apply_merges(store, [dedupe.explicit_group(store, "renn", ["captain-renn"])])
    sheets = charmemory.load(store)
    assert "captain-renn" not in sheets, sheets
    assert [(m.text, m.other) for m in sheets["renn"].memories] == [
        ("Hollis saved Renn.", "hollis-wren"), ("Renn lost an eye.", ""), ("Renn blames himself.", "")], sheets["renn"]
    assert sheets["hollis-wren"].memories[0].other == "renn", sheets["hollis-wren"]
    stamp = Path(done["backup"]).name
    r = c.post("/api/saves/no-such/duplicates/restore", json={"backup": stamp})
    assert r.status_code in (400, 404)
    from srv import dedupe_api
    real = dedupe_api._engine
    dedupe_api._engine = lambda slug: type("E", (), {"store": store})()
    try:
        r = c.post(f"/api/saves/x/duplicates/restore", json={"backup": stamp})
    finally:
        dedupe_api._engine = real
    assert r.status_code == 200 and charmemory.FILE in r.json()["restored"], r.text
    assert store.read(charmemory.FILE) == before, store.read(charmemory.FILE)
    assert (Path(store.dir) / dedupe.BACKUP_DIR / r.json()["backed_up_as"] / charmemory.FILE).exists()
    print("9. a merge carries memories and the lines about them to the one kept, and its undo restores them")


def test_editor_routes():
    """10."""
    slug = c.post("/api/saves", json={"title": "Memory edit", "mode": "simple", "premise": "A harbour."}).json()["slug"]
    base = f"/api/saves/{slug}/world"
    entry = {"title": "Hollis Wren", "slug": "hollis-wren", "body": "The tavern keeper."}
    assert c.put(f"{base}/pieces/characters.md", json={"entry": entry, "memories": ["Hollis fears water."]}).status_code == 200
    store = server.core._engine(slug).store
    assert c.get(f"{base}/full").json()["memories"] == {"hollis-wren": ["Hollis fears water."]}
    seen = ["Hollis fears water."]
    charmemory.add(store, [("hollis-wren", Memory("The player saved Hollis.", "helped", "player", 5, 1, 4))],
                   store.entries("characters.md"))                              # a fold, while the editor was open
    r = c.put(f"{base}/pieces/characters.md", json={"entry": entry, "old_slug": "hollis-wren",
                                                    "memories": ["Hollis fears deep water.", "- Hollis sings."],
                                                    "memories_seen": seen})
    assert r.status_code == 200, r.text
    assert lines(store, "hollis-wren") == ["Hollis fears deep water.", "Hollis sings.",
                                           "[T1-4] helped, player, 5/5: The player saved Hollis."], lines(store, "hollis-wren")
    assert c.put(f"{base}/pieces/characters.md", json={"entry": entry, "old_slug": "hollis-wren"}).status_code == 200
    assert len(lines(store, "hollis-wren")) == 3, "a save without the list left them"
    moved = {**entry, "slug": "hollis"}
    assert c.put(f"{base}/pieces/characters.md", json={"entry": moved, "old_slug": "hollis-wren"}).status_code == 200
    assert len(lines(store, "hollis")) == 3 and lines(store, "hollis-wren") == []
    for bad in ({"memories": "text"}, {"memories": [1]}, {"memories": ["x" * 601]}, {"memories": ["x"] * 201},
                {"memories_seen": "no"}):
        r = c.put(f"{base}/pieces/characters.md", json={"entry": moved, "old_slug": "hollis", **bad})
        assert r.status_code == 400, (bad, r.status_code)
    assert len(lines(store, "hollis")) == 3
    assert c.delete(f"{base}/pieces/characters.md/hollis").status_code == 200
    assert "hollis" not in charmemory.load(store), store.read(charmemory.FILE)
    other = {"title": "Brass key", "slug": "brass-key", "body": "A key."}
    assert c.put(f"{base}/pieces/items.md", json={"entry": other, "memories": ["x y z"]}).status_code == 200
    assert "brass-key" not in charmemory.load(store), "only characters remember"
    files = c.get(f"/api/saves/{slug}/files").json()["files"]
    assert any(f["rel"] == charmemory.FILE and f["exists"] for f in files), files
    print("10. the story editor reads and saves memories without losing a new one, moves and drops them with the character")


def test_companion():
    """11."""
    lib, store = story(card("Hollis Wren", companion="true"))
    charmemory.save_sheets(store, {"hollis-wren": charmemory.Sheet("Hollis Wren", [Memory("Hollis fears water.")], [])})

    class Talker:
        model, gen, msgs = "stub", {}, None

        def stream(self, messages, **k):
            self.msgs = messages
            yield "Aye."

    for flag, want in ((True, True), (False, False)):
        eng = _engine(store, character_memories=flag)
        eng.llm = Talker()
        list(eng.companion_chat("Hollis Wren", "How are you?"))
        assert ("Hollis fears water." in eng.llm.msgs[0]["content"]) is want, (flag, eng.llm.msgs[0]["content"])
    print("11. a companion's private chat knows what they remember")


def test_settings_and_rules():
    """12."""
    assert c.get("/api/settings").json()["memory"]["character_memories"] is True
    s = c.get("/api/settings").json()
    r = c.put("/api/settings", json={"mode": "local", "memory": {"character_memories": False}})
    assert r.status_code == 200, r.text
    assert c.get("/api/settings").json()["memory"]["character_memories"] is False, s
    assert load_config().memory.get("character_memories") is False
    assert c.put("/api/settings", json={"mode": "local", "memory": {"character_memories": True}}).status_code == 200
    assert "## What characters remember" in templates.WRITER_RULES
    assert templates.RULES_VERSION == 12
    assert "d665fb100f8481399da5eb7d394e642eedc68b7c51e502f373b1f53014716765" in templates._SHIPPED_RULE_HASHES["writer-rules.md"]
    assert charmemory.FILE in templates.PLAY_FILES
    print("12. the switch is on unless turned off, and the writer rules say how memories are used")


for fn in (test_collected, test_refused, test_filed_under_the_player, test_repeats_and_limits, test_cap, test_card_rewrite_and_safety,
           test_what_the_writer_sees, test_switch_off, test_undo_and_branch, test_merge, test_editor_routes, test_companion,
           test_settings_and_rules):
    fn()
print("\nCHARACTER MEMORIES TESTS PASSED")

"""Changing an established fact (D-089).

What was missing. A fact is written down in many places, and editing one left the others saying the old thing; the next
summary of old turns could write it straight back. There was no way to say "this is true now".

 1) the statement is told to the writer every turn, kept in a tiny prompt, in the stable part of a cached one
 2) replacing wording changes cards, facts, summaries and memories, whole words only, and never a slug, an anchor, a link,
    an attribute name or a memory's tag
 3) undo puts back the lines it changed, leaves and reports lines changed since, and drops the statement
 4) refusals change nothing
 5) summaries, the long-term arc, redone summaries, memory catch-ups and a companion's chat are told the changes
 6) a branch keeps the latest changes even from an older snapshot
 7) only the newest statements are told, within a character budget; a hand-written line counts
 8) the routes: preview, make, list, undo, with their refusals and the turn lock
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-retcon-"))
os.environ["CODERAIN_HOME"] = str(WORK)

import server                                                                      # noqa: E402,F401
from fastapi.testclient import TestClient                                          # noqa: E402
from coderain import charmemory, retcon                                            # noqa: E402
from coderain.charmemory import Memory                                             # noqa: E402
from coderain.config import load_config                                            # noqa: E402
from coderain.engine import Engine                                                 # noqa: E402
from coderain.memory import AUTHOR_CHANGES_TITLE, Entry, Library                   # noqa: E402
from coderain.summarizer import Summarizer                                         # noqa: E402

c = TestClient(server.app, raise_server_exceptions=False)
_n = [0]


def story():
    _n[0] += 1
    lib = Library(WORK / f"lib{_n[0]}")
    store = lib.store(lib.create_story(f"Retcon {_n[0]}", "A ferry town."))
    store.upsert_entry("characters.md", Entry(title="Hollis Wren", slug="hollis-wren", aliases=["Hollis"],
                                              attrs={"relationships": "corwin-tide: his brother is Corwin"},
                                              body="Hollis's brother is Corwin. See [[character:corwin]] and Corwinson."))
    store.upsert_entry("characters.md", Entry(title="Corwin Tide", slug="corwin-tide", body="A ferryman."))
    store.upsert_entry("memory/scenes.md", Entry(title="Scene 1", slug="scene-1", attrs={"turns": "1-4"},
                                                 body="Corwin and [[character:corwin-tide]] argue."))
    store.add_facts(["Corwin owns the ferry."])
    store.write("memory/timeline.md", "# Timeline\n- [T1-4] corwin argues with Hollis\n")
    charmemory.save_sheets(store, {"hollis-wren": charmemory.Sheet(
        "Hollis Wren", [Memory("Corwin lied to Hollis.", "betrayed", "corwin-tide", 4, 1, 4)], [])})
    return lib, store


def snapshot_files(store):
    return {rel: store.read(rel) for rel in retcon._targets(store) + [retcon.FILE]}


def test_told():
    """1."""
    lib, store = story()
    retcon.apply(store, "Hollis's brother is Bram, not Corwin.")
    system = store.assemble([], "I wait.")[0]["content"]
    assert f"## {AUTHOR_CHANGES_TITLE}\n- Hollis's brother is Bram, not Corwin." in system, system[-1500:]
    cached, volatile = store.assemble_parts([], "I wait.", layout="cache")
    assert "brother is Bram" in cached[0]["content"] and "brother is Bram" not in volatile
    assert "brother is Bram" in store.assemble([], "I wait.", budget_tokens=60)[0]["content"], "cut from a tiny prompt"
    print("1. the writer is told every turn, even in a tiny prompt, in the stable part of a cached one")


def test_replace_and_undo():
    """2. and 3."""
    lib, store = story()
    before = snapshot_files(store)
    made = retcon.apply(store, "The brother is Bram.", "Corwin", "Bram")
    card = store.read("characters.md")
    assert "Hollis's brother is Bram." in card and "[[character:corwin]]" in card and "Corwinson" in card, card
    assert "relationships: corwin-tide: his brother is Bram" in card, card
    assert "## Bram Tide  {#corwin-tide}" in card, "the name changes, the anchor stays"
    scenes = store.read("memory/scenes.md")
    assert "Bram and [[character:corwin-tide]] argue." in scenes, scenes
    assert "- Bram owns the ferry." in store.read("memory/facts.md")
    assert "- [T1-4] Bram argues with Hollis" in store.read("memory/timeline.md"), "any case"
    assert [m.line() for m in charmemory.memories_of(store, "hollis-wren")] == [
        "[T1-4] betrayed, corwin-tide, 4/5: Bram lied to Hollis."], charmemory.memories_of(store, "hollis-wren")
    assert made["lines"] == 7 and "memory/facts.md" in made["files"], made
    assert [x["text"] for x in retcon.listing(store)] == ["The brother is Bram."] and retcon.listing(store)[0]["undoable"]
    corwin = retcon._pattern("Corwin")
    for kept in ("holder: corwin", "links: corwin, brinewick", "characters: corwin, hollis-wren", "locations: corwin",
                 "quests: corwin", "state_changes: quests.corwin -> done", "## Corwin", "turns: 1-4"):
        assert retcon.replace_line(kept, corwin, "Bram") == kept, (kept, retcon.replace_line(kept, corwin, "Bram"))
    assert retcon.replace_line("## Opening", retcon._pattern("Opening"), "Start") == "## Opening"
    got = retcon.replace_line("relationships: corwin: owes Corwin; bram = Corwin's friend; corwin", corwin, "Bram")
    assert got == "relationships: corwin: owes Bram; bram = Bram's friend; corwin", got
    assert retcon.replace_line("when: the day Corwin left", corwin, "Bram") == "when: the day Bram left"
    for kept, word in (("stats: strength 3, agility 1", "strength"), ("skills: rowing (strength)", "strength"),
                       ("status: open", "open"), ("status: resolved", "resolved"), ("pinned: true", "true"),
                       ("rarity: rare", "rare"), ("weight: critical", "critical")):
        assert retcon.replace_line(kept, retcon._pattern(word), "x1") == kept, kept
    assert retcon.replace_line("status: open to bribes", retcon._pattern("open"), "closed") == "status: closed to bribes"
    assert retcon.replace_line("wants: wants more", retcon._pattern("wants"), "needs") == "wants: needs more"
    assert retcon.replace_line("- [T3] hurt, player, 4/5: hurt", retcon._pattern("hurt"), "sore") == \
        "- [T3] hurt, player, 4/5: sore"
    print("2. wording is replaced as whole words, never inside slugs, anchors, links, attribute names or tags")
    out = retcon.undo(store, made["id"])
    assert out == {"restored": 7, "kept": []} and snapshot_files(store) == before, out
    made = retcon.apply(store, "The brother is Bram.", "Corwin", "Bram")
    store.write("memory/facts.md", store.read("memory/facts.md").replace("Bram owns the ferry.", "Bram sold the ferry."))
    store.add_facts(["Bram likes tea."])
    out = retcon.undo(store, made["id"])
    assert out["restored"] == 6 and out["kept"] == [{"file": "memory/facts.md", "line": "- Bram owns the ferry."}], out
    assert "Bram sold the ferry." in store.read("memory/facts.md") and "Bram likes tea." in store.read("memory/facts.md")
    assert retcon.changes(store) == [] and not list((Path(store.dir) / retcon.UNDO_DIR).glob("*.json"))
    try:
        retcon.undo(store, made["id"])
        raise AssertionError("undone twice")
    except KeyError:
        pass
    print("3. undo puts the changed lines back, leaves ones changed since, and drops the statement")


def test_refusals():
    """4."""
    lib, store = story()
    before = snapshot_files(store)
    for args in (("",), ("x" * 301,), ("True now.", "C", "Bram"), ("True now.", "Corwin", ""), ("True now.", "", "Bram"),
                 ("True now.", "Corwin", "Corwin"), ("True now.", "x" * 201, "y")):
        try:
            retcon.apply(store, *args)
            raise AssertionError(f"accepted {args[0][:20]!r} {args[1:]}")
        except ValueError:
            pass
    assert snapshot_files(store) == before and not (Path(store.dir) / retcon.UNDO_DIR).exists()
    for bad in ("../x", "r1/..", "x1", ""):
        assert retcon.record(store, bad) is None
    print("4. refusals change nothing")


class Recorder:
    model, gen = "stub", {}

    def __init__(self):
        self.asked, self.msgs = [], None

    def complete(self, messages, **k):
        self.asked.append(messages[-1]["content"])
        return json.dumps({"scene_summary": "Quiet.", "arc": "Quiet."})

    def stream(self, messages, **k):
        self.msgs = messages
        yield "Aye."


def test_summaries_told():
    """5."""
    lib, store = story()
    for i in range(12):
        store.append_turn("player" if i % 2 == 0 else "narrator", f"Hollis Wren and turn {i}.")

    class Cfg:
        memory = {"medium_fold_after": 4, "medium_fold_size": 4, "long_fold_after": 1, "long_fold_size": 1}

    llm = Recorder()
    s = Summarizer(Cfg(), store, llm)
    s.maybe_fold()
    assert llm.asked and not any(retcon.FOLD_HEAD in a for a in llm.asked)
    retcon.apply(store, "The brother is Bram.")
    told = f"{retcon.FOLD_HEAD}\n- The brother is Bram."
    for i in range(12, 20):
        store.append_turn("player" if i % 2 == 0 else "narrator", f"Hollis Wren and turn {i}.")
    llm.asked.clear()
    s.maybe_fold()
    assert len(llm.asked) >= 2 and all(a.startswith(told) for a in llm.asked), [a[:80] for a in llm.asked]
    llm.asked.clear()
    s.refold_scene("scene-1")
    assert llm.asked and llm.asked[0].startswith(told), llm.asked[0][:80]
    state = store.state()
    state.pop("memory_ranges", None)
    store.write_state(state)
    step = s.catch_up_step()
    assert step and step["payload"].startswith(told), step and step["payload"][:80]
    store.upsert_entry("characters.md", Entry(title="Hollis Wren", slug="hollis-wren", attrs={"companion": "true"}, body="x"))
    cfg = load_config()
    cfg.generation.update({"trinity_brain": False, "think": False})
    eng = Engine(cfg, store)
    eng.llm = llm
    list(eng.companion_chat("Hollis Wren", "Hello."))
    assert "The brother is Bram." in llm.msgs[0]["content"] and "CHANGED BY THE AUTHOR" in llm.msgs[0]["content"]
    print("5. summaries, the arc, a redone summary, a catch-up and a companion are told")


def test_branch():
    """6."""
    lib, store = story()
    for i in range(10):
        store.append_turn("player" if i % 2 == 0 else "narrator", f"Turn {i}.")
    store.snapshot(keep=5)
    for i in range(10, 14):
        store.append_turn("player" if i % 2 == 0 else "narrator", f"Turn {i}.")
    store.snapshot(keep=5)
    retcon.apply(store, "The brother is Bram.")
    new = lib.store(lib.saves.branch(store.dir.name, 10)[0])
    assert [t for _i, t in retcon.changes(new)] == ["The brother is Bram."], retcon.changes(new)
    print("6. a branch keeps the latest changes")


def test_budget():
    """7."""
    lib, store = story()
    store.write(retcon.FILE, "# x\n\n- A hand-written change.\n" + "".join(f"- [r{i}] Change number {i}.\n" for i in range(25)))
    said = retcon.lines_for_prompt(store)
    assert said.splitlines()[0] == "- Change number 5." and said.splitlines()[-1] == "- Change number 24.", said
    assert retcon.changes(store)[0] == ("", "A hand-written change.")
    assert retcon.listing(store)[-1] == {"id": "", "text": "A hand-written change.", "undoable": False, "old": "", "new": "",
                                         "lines": 0}
    store.write(retcon.FILE, "- A.\n- " + "b" * 300 + "\n" + "".join(f"- {'c' * 290} {i}\n" for i in range(15)))
    said = retcon.lines_for_prompt(store)
    assert len(said) <= retcon.SHOWN_CHARS and said.splitlines()[-1].endswith(" 14"), len(said)
    assert retcon.apply(store, "After the hand-written ones.")["id"] == "r1"
    print("7. the newest changes within a budget are told; hand-written lines count but have no undo")


def test_routes():
    """8."""
    slug = c.post("/api/saves", json={"title": "Retcon routes", "mode": "simple", "premise": "Corwin keeps the ferry."}).json()["slug"]
    base = f"/api/saves/{slug}/changes"
    assert c.get(base).json() == {"changes": []}
    got = c.post(f"{base}/preview", json={"old": "corwin", "new": "Bram"}).json()
    assert got["count"] == 1 and got["matches"][0] == {"file": "premise.md", "before": "Corwin keeps the ferry.",
                                                       "after": "Bram keeps the ferry."}, got
    got = c.post(f"{base}/preview", json={"old": "Corwin"}).json()
    assert got["count"] == 1 and got["matches"][0]["after"] == got["matches"][0]["before"], got
    for body in ({"old": 5}, {"old": "x" * 201}, {"old": "a", "new": ["b"]}):
        assert c.post(f"{base}/preview", json=body).status_code == 400, body
    for body in ({}, {"text": "T.", "old": "Corwin"}, {"text": 1}):
        assert c.post(base, json=body).status_code == 400, body
    r = c.post(base, json={"text": "Bram keeps the ferry now.", "old": "Corwin", "new": "Bram"})
    assert r.status_code == 200 and r.json()["made"]["lines"] == 1 and len(r.json()["changes"]) == 1, r.text
    store = server.core._engine(slug).store
    assert "Bram keeps the ferry." in store.read("premise.md")
    assert server.core._gen_lock.acquire(blocking=False)
    try:
        assert c.post(base, json={"text": "Mid-turn."}).status_code == 409
        assert c.delete(f"{base}/r1").status_code == 409
    finally:
        server.core._gen_lock.release()
    assert c.delete(f"{base}/r9").status_code == 404
    r = c.delete(f"{base}/r1")
    assert r.status_code == 200 and r.json()["undone"]["restored"] == 1 and r.json()["changes"] == [], r.text
    assert "Corwin keeps the ferry." in store.read("premise.md")
    assert c.get("/api/saves/no-such/changes").status_code == 404
    print("8. the routes preview, make, list and undo, refuse bad input, and wait for a turn")


for fn in (test_told, test_replace_and_undo, test_refusals, test_summaries_told, test_branch, test_budget, test_routes):
    fn()
print("\nRETCON TESTS PASSED")

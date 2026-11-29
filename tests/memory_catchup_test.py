"""Reading earlier turns for characters' memories, and noticing doubled characters (D-088).

What was missing. Memories are collected as turns are summarised (D-087), so a story already under way, or summarised while
the switch was off, had none for what happened before. And a doubled character was only found by someone opening the
Duplicates dialog.

  1) a summary that asked for memories notes which turns it read; one with the switch off, or that failed, does not
  2) the unread turns, in parts of at most 10 turns and 24,000 characters
  3) a part naming no one is noted without a model call; a request lists the characters it names, with their other names
  4) an answer is checked like a summary's and tagged with the part's turns; if the story changed meanwhile, nothing is kept
  5) a branch or an undo past a summary makes those turns unread again
  6) the routes: what is left, one run at a time, stop between parts, a bad answer stops the run and keeps what was read,
     refused when the switch is off
  7) possibly-doubled characters are reported once each, in the reply's notes; places are not; nothing is merged
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-catchup-"))
os.environ["CODERAIN_HOME"] = str(WORK)

import server                                                                      # noqa: E402,F401
from fastapi.testclient import TestClient                                          # noqa: E402
from coderain import charmemory                                                    # noqa: E402
from coderain.memory import Entry, Library                                         # noqa: E402
from coderain.summarizer import CATCH_UP_CHARS, Summarizer                         # noqa: E402

c = TestClient(server.app, raise_server_exceptions=False)
_n = [0]


class _Cfg:
    def __init__(self, **memory):
        self.memory = {"medium_fold_after": 4, "medium_fold_size": 4, **memory}


class Model:
    """Answers each call with the next reply (a dict is sent as JSON, a string as written); `gate` holds a call until set."""
    model, gen = "stub", {}

    def __init__(self, *replies):
        self.replies, self.asked, self.gate = list(replies), [], None

    def complete(self, messages, **k):
        self.asked.append((messages[0]["content"], messages[-1]["content"]))
        if self.gate is not None:
            self.gate.wait(20)
        got = self.replies.pop(0) if self.replies else {"memories": []}
        return got if isinstance(got, str) else json.dumps(got)


def card(title, **kw):
    return Entry(title=title, slug=title.lower().replace(" ", "-"), body=f"{title} is here.", **kw)


def story(*cards, turns=24):
    _n[0] += 1
    lib = Library(WORK / f"lib{_n[0]}")
    store = lib.store(lib.create_story(f"Catch {_n[0]}", "A ferry town."))
    for e in cards:
        store.upsert_entry("characters.md", e)
    for i in range(turns):
        store.append_turn("player" if i % 2 == 0 else "narrator", f"Turn {i + 1} at the quay.")
    return lib, store


def mem(who, what, other="player"):
    return {"who": who, "with": other, "kind": "helped", "weight": 4, "what": what}


def folded(store, n):
    state = store.state()
    state["folded_turns"] = n
    store.write_state(state)


def test_folds_note_what_they_read():
    """1."""
    lib, store = story(card("Hollis Wren"), turns=16)
    Summarizer(_Cfg(), store, Model({"scene_summary": "a"}, {"scene_summary": "b"}, {"scene_summary": "c"})).maybe_fold()
    assert store.state()["memory_ranges"] == [[1, 12]], store.state()
    lib, store = story(card("Hollis Wren"), turns=16)
    Summarizer(_Cfg(character_memories=False), store, Model({"scene_summary": "a"})).maybe_fold()
    assert "memory_ranges" not in store.state() and store.state()["folded_turns"] == 12, store.state()
    lib, store = story(card("Hollis Wren"), turns=8)
    Summarizer(_Cfg(), store, Model("not json at all", "still not")).maybe_fold()
    assert store.state()["folded_turns"] == 4 and "memory_ranges" not in store.state(), store.state()
    print("1. a summary that asked for memories notes its turns; switched off or failed, it does not")


def test_parts():
    """2."""
    lib, store = story(card("Hollis Wren"), turns=40)
    s = Summarizer(_Cfg(), store, Model())
    folded(store, 33)
    state = store.state()
    state["memory_ranges"] = [[3, 4], [30, 31], ["x", 1], [9, 2]]
    store.write_state(state)
    assert s.memory_gaps() == [(1, 2), (5, 14), (15, 24), (25, 29), (32, 33)], s.memory_gaps()
    assert charmemory.ranges([[5, 8], [1, 4], [9, 9], [20, 22]]) == [[1, 9], [20, 22]]
    assert charmemory.ranges([[True, 2], [0, 3], [1.5, 2], [2, 1], "x", [1]]) == []
    lib, store = story(card("Hollis Wren"), turns=6)
    for i in range(3):
        store.update_turn(i, "x" * (CATCH_UP_CHARS // 2 + 1))
    folded(store, 6)
    assert Summarizer(_Cfg(), store, Model()).memory_gaps() == [(1, 1), (2, 2), (3, 6)]
    print("2. only unread summarised turns, in parts within both limits")


def test_requests_and_answers():
    """3. and 4."""
    lib, store = story(card("Hollis Wren", aliases=["Hol"]), card("Corwin Tide"), turns=24)
    store.update_turn(12, "Hol pulls you out of the water.")
    folded(store, 20)
    s = Summarizer(_Cfg(), store, Model({"memories": [mem("hollis-wren", "Hollis pulled the player out of the water.")]}))
    step = s.catch_up_step()
    assert (step["first"], step["last"]) == (11, 20), (step["first"], step["last"])
    assert store.state()["memory_ranges"] == [[1, 10]], "a part naming no one was not noted"
    assert "- hollis-wren: Hollis Wren (also: Hol)" in step["payload"] and "corwin" not in step["payload"], step["payload"]
    assert "Hol pulls you out" in step["payload"]
    answer, why = s.ask_memories(step)
    assert why == "", why
    assert '"memories"' in s.llm.asked[0][0] and '"scene_summary"' not in s.llm.asked[0][0]
    events = s.apply_catch_up(step, answer)
    assert events == ["memory: Hollis Wren will remember 1 new thing"], events
    assert [m.line() for m in charmemory.memories_of(store, "hollis-wren")] == [
        "[T11-20] helped, player, 4/5: Hollis pulled the player out of the water."]
    assert store.state()["memory_ranges"] == [[1, 20]] and s.catch_up_step() is None
    print("3-4. a part naming no one is free; the request lists who it names; answers are tagged with the part's turns")
    lib, store = story(card("Hollis Wren"), turns=12)
    store.update_turn(1, "Hollis Wren waves.")
    folded(store, 8)
    s = Summarizer(_Cfg(), store, Model())
    step = s.catch_up_step()
    store.update_turn(2, "Something else happened.")
    assert s.apply_catch_up(step, {"memories": [mem("hollis-wren", "Hollis Wren waved to the player.")]}) is None
    assert charmemory.memories_of(store, "hollis-wren") == [] and "memory_ranges" not in store.state()
    print("   a story changed while the model answered keeps nothing from it")


def test_branch_and_undo():
    """5."""
    lib, store = story(card("Hollis Wren"), turns=16)
    Summarizer(_Cfg(), store, Model({"scene_summary": "a"}, {"scene_summary": "b"}, {"scene_summary": "c"})).maybe_fold()
    new = lib.store(lib.saves.branch(store.dir.name, 6)[0])
    assert new.state()["folded_turns"] == 4 and new.state()["memory_ranges"] == [[1, 4]], new.state()
    store.drop_last_turns(9)
    store.trim_folds_to_transcript()
    assert store.state()["memory_ranges"] == [[1, 4]], store.state()
    print("5. a branch or undo past a summary leaves those turns unread")


def wait_for(url, state, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        got = c.get(url).json()
        if (got.get("run") or {}).get("state") == state:
            return got
        time.sleep(0.05)
    raise AssertionError(f"the run never reached {state}: {c.get(url).json()}")


def played(title, turns=40):
    slug = c.post("/api/saves", json={"title": title, "mode": "simple", "premise": "A harbour."}).json()["slug"]
    c.put(f"/api/saves/{slug}/world/pieces/characters.md",
          json={"entry": {"title": "Hollis Wren", "slug": "hollis-wren", "body": "The tavern keeper."}})
    eng = server.core._engine(slug)
    eng.summarizer.llm = eng.llm = Model()
    for i in range(turns):
        eng.store.append_turn("player" if i % 2 == 0 else "narrator", f"Hollis Wren does thing {i + 1}.")
    folded(eng.store, turns)
    return slug, eng, f"/api/saves/{slug}/memories/catch-up"


def test_routes():
    """6."""
    slug, eng, url = played("Catch routes")
    got = c.get(url).json()
    assert got == {"enabled": True, "parts": 4, "turns": 40, "run": None}, got
    eng.llm.replies = [{"memories": [mem("hollis-wren", f"Hollis Wren did thing number {i}.", "")]} for i in range(4)]
    assert c.post(url).status_code == 200
    got = wait_for(url, "done")
    assert got["parts"] == 0 and got["run"]["read"] == 4 and len(got["run"]["events"]) == 4, got
    assert "stop" not in got["run"], got
    assert len(charmemory.memories_of(eng.store, "hollis-wren")) == 4
    print("6. a run reads every part, one call each, and reports it")

    slug, eng, url = played("Catch stop")
    eng.llm.gate = threading.Event()
    assert c.post(url).status_code == 200
    r = c.post(url)
    assert r.status_code == 409, (r.status_code, r.text)
    other = c.post("/api/saves", json={"title": "Catch other", "mode": "simple", "premise": "A harbour."}).json()["slug"]
    assert c.post(f"/api/saves/{other}/memories/catch-up").status_code == 409, "two runs would crowd a local model"
    c.post(f"{url}/stop")
    eng.llm.gate.set()
    got = wait_for(url, "stopped")
    assert got["run"]["read"] <= 1 and got["parts"] >= 3, got
    print("   one run at a time; a stop takes effect between parts and keeps what was read")

    slug, eng, url = played("Catch garbage")
    eng.llm.replies = [{"memories": [mem("hollis-wren", "Hollis Wren kept the ferry running.", "")]}, "no", "no"]
    c.post(url)
    got = wait_for(url, "failed")
    assert "What was read before is kept" in got["run"]["error"] and got["run"]["read"] == 1 and got["parts"] == 3, got
    assert "did not give an answer" in got["run"]["error"], got
    assert len(charmemory.memories_of(eng.store, "hollis-wren")) == 1

    class Off(Model):
        def complete(self, messages, **k):
            raise ConnectionError("connection refused")

    slug, eng, url = played("Catch offline")
    eng.llm = Off()
    c.post(url)
    got = wait_for(url, "failed")
    assert "could not be reached" in got["run"]["error"] and got["run"]["read"] == 0, got
    print("   an answer the app cannot read, or no model, stops the run, says which, and keeps what was read")

    slug, eng, url = played("Catch hold")
    real, holding = eng.summarizer.catch_up_step, threading.Event()

    def slow_step():
        holding.set()
        time.sleep(1.5)                                     # the lock is held while the part is read
        return real()
    eng.summarizer.catch_up_step = slow_step
    c.post(url)
    assert holding.wait(5)
    r = c.put(f"/api/saves/{slug}/world/main", json={"title": "Catch hold", "premise": "A harbour.", "world": ""})
    assert r.status_code == 200, (r.status_code, r.text)
    c.post(f"{url}/stop")
    wait_for(url, "stopped")
    assert not server.core._memory_hold.is_set()
    print("   an edit that arrives while a part is being read waits for it")

    r = c.put("/api/settings", json={"mode": "local", "memory": {"character_memories": False}})
    assert r.status_code == 200
    r = c.post(url)
    assert r.status_code == 400 and "switched off" in r.json()["detail"], r.text
    assert c.get(url).json()["enabled"] is False
    c.put("/api/settings", json={"mode": "local", "memory": {"character_memories": True}})
    assert c.post("/api/saves/no-such-save/memories/catch-up").status_code == 404
    print("   refused when switched off")


def test_duplicate_notice():
    """7."""
    lib, store = story(card("Renn"), card("Captain Renn"), card("Hollis Wren"), turns=4)
    store.upsert_entry("locations.md", card("Chapel"))
    store.upsert_entry("locations.md", card("Lady Chapel"))
    s = Summarizer(_Cfg(), store, Model())
    got = s._duplicate_notice()
    assert got == ["memory: Captain Renn and Renn may be one and the same: see Memory, then Duplicates"] \
        or got == ["memory: Renn and Captain Renn may be one and the same: see Memory, then Duplicates"], got
    assert s._duplicate_notice() == [] and {e.slug for e in store.entries("characters.md")} >= {"renn", "captain-renn"}
    store.upsert_entry("characters.md", Entry(title="Hollis Wren", slug="hollis-wren-2", body="Again."))
    got = s._duplicate_notice()
    assert len(got) == 1 and got[0].count("Hollis Wren") == 2, got
    lib, store = story(card("Renn"), card("Captain Renn"), turns=8)
    events = Summarizer(_Cfg(), store, Model({"scene_summary": "a"})).maybe_fold()
    assert any("may be one and the same" in e for e in events), events
    s = Summarizer(_Cfg(), store, Model())
    s.store.write_state({"folded_turns": 0, "folded_scenes": 0, "duplicates_noted": "junk"})
    assert len(s._duplicate_notice()) == 1
    print("7. doubled characters are reported once each, in the notes, and nothing is merged")


for fn in (test_folds_note_what_they_read, test_parts, test_requests_and_answers, test_branch_and_undo, test_routes,
           test_duplicate_notice):
    fn()
print("\nMEMORY CATCH-UP TESTS PASSED")
